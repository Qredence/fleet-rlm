"""Workspace model settings and LLM provider records."""

from collections.abc import Iterable
from contextlib import suppress
from datetime import datetime
from typing import Any, TypedDict, Unpack
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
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

from fleet_rlm import llm
from fleet_rlm.config import ProviderApiMode, ProviderCredentialSource, ProviderDialect
from fleet_rlm.db.core import on_conflict
from fleet_rlm.db.models import (
    LLM_PROVIDER_NAME_CONSTRAINT,
    JsonObject,
    LLMProvider,
    ProviderConflictError,
    SessionFactory,
    UserAccount,
    WorkspaceSettings,
)


async def get_workspace_settings_overrides(db: SessionFactory) -> dict[str, Any]:
    async with db() as connection:
        row = await connection.get(WorkspaceSettings, 1)
        return {} if row is None else dict(llm.settings_object(row.overrides))


MODEL_ROLES = {
    "llm_model": "Primary LLM",
    "sub_llm_model": "Sub-LLM",
    "decision_model": "Decision Model",
}


def _owned(provider_id: UUID, owner: str | None) -> tuple[ColumnElement[bool], ...]:
    return (
        LLMProvider.id == provider_id,
        LLMProvider.owner_user_id.is_not_distinct_from(owner),
    )


def model_provider_id(value: object) -> UUID | None:
    try:
        parsed = llm.parse_provider_model(value)
    except ValueError as error:
        raise ProviderConflictError(str(error)) from None
    return parsed[0] if parsed is not None else None


async def _locked_provider(
    connection: AsyncSession, provider_id: UUID, owner: str | None
) -> LLMProvider | None:
    return await connection.scalar(
        select(LLMProvider).where(*_owned(provider_id, owner)).with_for_update()
    )


async def lock_model_providers(
    connection: AsyncSession, models: Iterable[object], *, owner: str | None
) -> None:
    """Hold the providers these models use. Another owner's provider counts as missing."""
    provider_ids = {
        provider_id for model in models if (provider_id := model_provider_id(model)) is not None
    }
    for provider_id in sorted(provider_ids):
        provider = await _locked_provider(connection, provider_id, owner)
        if provider is None:
            raise ProviderConflictError("The selected provider no longer exists")


async def update_workspace_settings_overrides(
    db: SessionFactory, changes: dict[str, Any]
) -> dict[str, Any]:
    # Merge under the singleton row lock. Null deletes only the named top-level fields.
    fields = {key: value for key, value in changes.items() if value is not None}
    removed = list(changes.keys() - fields.keys())
    statement = insert(WorkspaceSettings).values(id=1, overrides=fields)
    merged = WorkspaceSettings.overrides.concat(statement.excluded.overrides)
    if removed:
        merged = merged.self_group().op("-")(cast(removed, ARRAY(Text)))
    statement = statement.on_conflict_do_update(
        index_elements=[WorkspaceSettings.id],
        set_={"overrides": merged, "updated_at": func.now()},
    ).returning(WorkspaceSettings.overrides)
    async with db.begin() as connection:
        await lock_model_providers(connection, (fields.get(key) for key in MODEL_ROLES), owner=None)
        merged_overrides = (await connection.execute(statement)).scalar_one()
        # Validate what the upsert merged while the singleton row is still locked.
        return llm.sanitize_overrides(merged_overrides)


async def reset_workspace_settings_overrides(db: SessionFactory) -> dict[str, Any]:
    statement = (
        insert(WorkspaceSettings)
        .values(id=1, overrides={})
        .on_conflict_do_update(
            index_elements=[WorkspaceSettings.id],
            set_={"overrides": {}, "updated_at": func.now()},
        )
    )
    async with db.begin() as connection:
        await connection.execute(statement)
    return {}


async def list_llm_providers(db: SessionFactory, *, owner: str | None) -> list[LLMProvider]:
    async with db() as connection:
        rows = await connection.scalars(
            select(LLMProvider)
            .where(LLMProvider.owner_user_id.is_not_distinct_from(owner))
            .order_by(LLMProvider.name.asc(), LLMProvider.id.asc())
        )
        return list(rows)


async def get_llm_provider(
    db: SessionFactory, provider_id: UUID, *, owner: str | None
) -> LLMProvider | None:
    """Read one of this owner's providers. No owner means the server's."""
    async with db() as connection:
        return await connection.scalar(select(LLMProvider).where(*_owned(provider_id, owner)))


class _ProviderFields(TypedDict, total=False):
    credential_source: ProviderCredentialSource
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
    owner: str | None,
    name: str,
    dialect: ProviderDialect,
    api_mode: ProviderApiMode = "auto",
    **fields: Unpack[_ProviderFields],
) -> LLMProvider:
    if fields.keys() - _ProviderFields.__annotations__.keys():
        raise TypeError("Unknown provider field")
    provider = LLMProvider(
        owner_user_id=owner, name=name, dialect=dialect, api_mode=api_mode, **fields
    )
    with on_conflict(
        LLM_PROVIDER_NAME_CONSTRAINT,
        ProviderConflictError(f"An LLM provider named '{name}' already exists"),
    ):
        async with db.begin() as connection:
            connection.add(provider)
    return provider


async def update_llm_provider(
    db: SessionFactory,
    provider_id: UUID,
    *,
    owner: str | None,
    expected_updated_at: datetime | None = None,
    **values: Unpack[_ProviderChanges],
) -> LLMProvider | None:
    if values.keys() - _ProviderChanges.__annotations__.keys():
        raise TypeError("Unknown provider field")
    if not values:
        return await get_llm_provider(db, provider_id, owner=owner)
    with on_conflict(
        LLM_PROVIDER_NAME_CONSTRAINT,
        ProviderConflictError(f"An LLM provider named '{values.get('name')}' already exists"),
    ):
        async with db.begin() as connection:
            stmt = update(LLMProvider).where(*_owned(provider_id, owner))
            if expected_updated_at is not None:
                stmt = stmt.where(LLMProvider.updated_at == expected_updated_at)
            row = await connection.scalar(
                stmt.values(updated_at=func.now(), **values).returning(LLMProvider)
            )
            if row is None and await connection.scalar(
                select(LLMProvider.id).where(*_owned(provider_id, owner))
            ):
                raise ProviderConflictError("Provider changed during the request; retry")
            return row


def _guard_provider_removal(
    models: dict[str, Any], provider_id: UUID, defaults: str = "workspace defaults"
) -> None:
    roles = []
    for field, role in MODEL_ROLES.items():
        with suppress(ProviderConflictError):
            if model_provider_id(models.get(field)) == provider_id:
                roles.append(role)
    if roles:
        raise ProviderConflictError(
            f"Provider is assigned to {defaults}: {', '.join(roles)}. "
            "Choose a replacement in Models before deleting it."
        )


async def delete_llm_provider(
    db: SessionFactory, provider_id: UUID, *, owner: str | None
) -> LLMProvider | None:
    async with db.begin() as connection:
        provider = await _locked_provider(connection, provider_id, owner)
        if provider is None:
            return None
        if owner is None:
            workspace = await connection.get(WorkspaceSettings, 1)
            _guard_provider_removal(workspace.overrides if workspace else {}, provider_id)
        else:
            account = await connection.get(UserAccount, owner)
            _guard_provider_removal(
                account.models if account else {}, provider_id, "your default models"
            )
        await connection.delete(provider)
        return provider
