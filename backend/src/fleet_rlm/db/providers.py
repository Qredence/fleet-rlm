"""Workspace model settings and LLM provider records."""

from collections.abc import Iterable
from contextlib import suppress
from datetime import datetime
from typing import Any, TypedDict, Unpack
from uuid import UUID

from sqlalchemy import (
    Text,
    cast,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import (
    AsyncSession,
)

from ..config import ProviderApiMode, ProviderDialect
from .core import _on_conflict
from .models import (
    _LLM_PROVIDER_NAME_CONSTRAINT,
    ACTIVE_JOBS,
    JsonObject,
    LLMProvider,
    OptimizationConflictError,
    OptimizationJob,
    OptimizationPromotion,
    Session,
    SessionFactory,
    WorkspaceSettings,
)


async def get_workspace_settings_overrides(db: SessionFactory) -> dict[str, Any]:
    async with db() as connection:
        row = await connection.get(WorkspaceSettings, 1)
        if row is None or not row.overrides_json:
            return {}
        return dict(row.overrides_json)


_WORKSPACE_MODEL_ROLES = {
    "llm_model": "Primary LLM",
    "sub_llm_model": "Sub-LLM",
    "decision_model": "Decision Model",
}


def model_provider_id(value: object) -> UUID | None:
    if not isinstance(value, str) or not value.startswith("provider/"):
        return None
    try:
        _, provider_id, name = value.split("/", 2)
        if name.strip():
            return UUID(provider_id)
    except ValueError:
        raise OptimizationConflictError("Select a valid provider and model") from None
    raise OptimizationConflictError("Select a valid provider and model")


async def lock_model_providers(connection: AsyncSession, models: Iterable[object]) -> None:
    provider_ids = {
        provider_id for model in models if (provider_id := model_provider_id(model)) is not None
    }
    for provider_id in sorted(provider_ids):
        provider = await connection.get(LLMProvider, provider_id, with_for_update=True)
        if provider is None:
            raise OptimizationConflictError("The selected provider no longer exists")


async def update_workspace_settings_overrides(
    db: SessionFactory, changes: dict[str, Any]
) -> dict[str, Any]:
    # Merge under the singleton row lock. Null deletes only the named top-level fields.
    fields = {key: value for key, value in changes.items() if value is not None}
    removed = list(changes.keys() - fields.keys())
    statement = insert(WorkspaceSettings).values(id=1, overrides_json=fields)
    merged = WorkspaceSettings.overrides_json.concat(statement.excluded.overrides_json)
    if removed:
        merged = merged.self_group().op("-")(cast(removed, ARRAY(Text)))
    statement = statement.on_conflict_do_update(
        index_elements=[WorkspaceSettings.id],
        set_={"overrides_json": merged, "updated_at": func.now()},
    ).returning(WorkspaceSettings.overrides_json)
    async with db.begin() as connection:
        await lock_model_providers(connection, (fields.get(key) for key in _WORKSPACE_MODEL_ROLES))
        return (await connection.execute(statement)).scalar_one()


async def reset_workspace_settings_overrides(db: SessionFactory) -> dict[str, Any]:
    statement = (
        insert(WorkspaceSettings)
        .values(id=1, overrides_json={})
        .on_conflict_do_update(
            index_elements=[WorkspaceSettings.id],
            set_={"overrides_json": {}, "updated_at": func.now()},
        )
    )
    async with db.begin() as connection:
        await connection.execute(statement)
    return {}


def _config_references_provider(config: Any, provider_id_str: str) -> bool:
    if isinstance(config, dict):
        for key, value in config.items():
            if key == "provider_id" and value == provider_id_str:
                return True
            if key.endswith("_provider_id") and value == provider_id_str:
                return True
            if key == "provider_ids" and isinstance(value, list) and provider_id_str in value:
                return True
            if isinstance(value, (dict, list)) and _config_references_provider(
                value, provider_id_str
            ):
                return True
    elif isinstance(config, list):
        return any(_config_references_provider(item, provider_id_str) for item in config)
    return False


async def list_llm_providers(db: SessionFactory) -> list[LLMProvider]:
    async with db() as connection:
        rows = await connection.scalars(
            select(LLMProvider).order_by(LLMProvider.name.asc(), LLMProvider.id.asc())
        )
        return list(rows)


async def get_llm_provider(db: SessionFactory, provider_id: UUID) -> LLMProvider | None:
    async with db() as connection:
        return await connection.get(LLMProvider, provider_id)


class _ProviderFields(TypedDict, total=False):
    base_url: str | None
    api_key_ciphertext: str | None
    api_key_hint: str | None
    default_model: str | None
    cached_models_json: list[JsonObject] | None
    last_tested_at: datetime | None


class _ProviderChanges(_ProviderFields, total=False):
    name: str
    dialect: ProviderDialect
    api_mode: ProviderApiMode


async def create_llm_provider(
    db: SessionFactory,
    *,
    name: str,
    dialect: ProviderDialect,
    api_mode: ProviderApiMode = "auto",
    **fields: Unpack[_ProviderFields],
) -> LLMProvider:
    if fields.keys() - _ProviderFields.__annotations__.keys():
        raise TypeError("Unknown provider field")
    provider = LLMProvider(name=name, dialect=dialect, api_mode=api_mode, **fields)
    with _on_conflict(
        _LLM_PROVIDER_NAME_CONSTRAINT,
        OptimizationConflictError(f"An LLM provider named '{name}' already exists"),
    ):
        async with db.begin() as connection:
            connection.add(provider)
    return provider


async def update_llm_provider(
    db: SessionFactory,
    provider_id: UUID,
    *,
    expected_updated_at: datetime | None = None,
    **values: Unpack[_ProviderChanges],
) -> LLMProvider | None:
    if values.keys() - _ProviderChanges.__annotations__.keys():
        raise TypeError("Unknown provider field")
    if not values:
        return await get_llm_provider(db, provider_id)
    with _on_conflict(
        _LLM_PROVIDER_NAME_CONSTRAINT,
        OptimizationConflictError(f"An LLM provider named '{values.get('name')}' already exists"),
    ):
        async with db.begin() as connection:
            stmt = update(LLMProvider).where(LLMProvider.id == provider_id)
            if expected_updated_at is not None:
                stmt = stmt.where(LLMProvider.updated_at == expected_updated_at)
            row = await connection.scalar(
                stmt.values(updated_at=func.now(), **values).returning(LLMProvider)
            )
            if row is None and await connection.get(LLMProvider, provider_id) is not None:
                raise OptimizationConflictError("Provider changed during the request; retry")
            return row


def _guard_workspace_provider_removal(overrides: dict[str, Any], provider_id: UUID) -> None:
    roles = []
    for field, role in _WORKSPACE_MODEL_ROLES.items():
        with suppress(OptimizationConflictError):
            if model_provider_id(overrides.get(field)) == provider_id:
                roles.append(role)
    if roles:
        raise OptimizationConflictError(
            f"Provider is assigned to workspace defaults: {', '.join(roles)}. "
            "Choose a replacement in Models before deleting it."
        )


async def delete_llm_provider(db: SessionFactory, provider_id: UUID) -> LLMProvider | None:
    async with db.begin() as connection:
        provider = await connection.get(LLMProvider, provider_id, with_for_update=True)
        if provider is None:
            return None
        workspace = await connection.get(WorkspaceSettings, 1)
        overrides = workspace.overrides_json if workspace else {}
        _guard_workspace_provider_removal(overrides or {}, provider_id)
        active_promo = await connection.scalar(
            select(OptimizationPromotion.id)
            .where(
                OptimizationPromotion.decision_provider_id == provider_id,
                OptimizationPromotion.active.is_(True),
            )
            .limit(1)
        )
        if active_promo is not None:
            raise OptimizationConflictError(
                "LLM provider is currently referenced by an active optimization promotion"
            )
        # Match UUID spellings already accepted by the model resolver.
        session_provider = func.split_part(Session.model_override, "/", 2)
        normalized_provider = func.lower(
            func.regexp_replace(session_provider, "urn:|uuid:|[-{}]", "", "g")
        )
        session_ref = await connection.scalar(
            select(Session.id)
            .where(
                Session.model_override.like("provider/%/_%"), normalized_provider == provider_id.hex
            )
            .limit(1)
        )
        if session_ref is not None:
            raise OptimizationConflictError(
                "Provider is assigned to a session model override. "
                "Choose a replacement in the session before deleting it."
            )
        active_jobs = (await connection.scalars(select(OptimizationJob).where(ACTIVE_JOBS))).all()
        provider_id_str = str(provider_id)
        for job in active_jobs:
            if job.decision_provider_id == provider_id or _config_references_provider(
                job.config_json, provider_id_str
            ):
                raise OptimizationConflictError(
                    "LLM provider is currently in use by an active optimization job"
                )
        await connection.delete(provider)
        return provider
