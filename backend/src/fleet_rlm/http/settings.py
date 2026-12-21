"""Workspace settings and interactive model selection."""

import asyncio
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal, cast

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .. import chatgpt_plan, llm_registry
from .. import db as store
from ..config import Settings
from ..skills import read_skill_calibration
from .dependencies import (
    Runtime,
    RuntimeDep,
    _display_endpoint_url,
    _local_chatgpt,
    _skill_registry,
)
from .models import (
    CatalogModel,
    WorkspaceSettingsFields,
    _effective_settings,
    _merge_settings,
    _registered_model_reference,
    _sanitize_overrides,
    _settings_fields,
    _validate_decision_model,
    cached_models,
)

router = APIRouter()


_NON_EMPTY_SETTINGS_FIELDS = (
    "llm_model",
    "sub_llm_model",
    "decision_model",
)


class WorkspaceSettingsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    llm_model: str | None = None
    sub_llm_model: str | None = None
    decision_model: str | None = None
    rlm_max_iters: int | None = Field(default=None, ge=1, le=100)
    rlm_max_llm_calls: int | None = Field(default=None, ge=1, le=500)
    rlm_max_depth: int | None = Field(default=None, ge=1, le=7)
    rlm_max_output_chars: int | None = Field(default=None, ge=500, le=200_000)
    history_max_turns: int | None = Field(default=None, ge=0, le=100)
    history_max_chars: int | None = Field(default=None, ge=1_000, le=200_000)
    daytona_exec_timeout_seconds: int | None = Field(default=None, ge=5, le=600)

    @field_validator(*_NON_EMPTY_SETTINGS_FIELDS)
    @classmethod
    def validate_non_empty(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Must not be empty")
        return cleaned


GateState = Literal["none", "verified", "floating", "mismatch", "unknown"]
WORKSPACE_DECISION_PROVIDER = "Workspace decision model"
_WORKSPACE_PROVIDER_ID = "workspace"


class GateCalibration(BaseModel):
    """Whether a decision gate runs on the model and provider it was calibrated against."""

    state: GateState
    source: Literal["promoted", "local"] | None = None
    calibrated_model: str | None = None
    calibrated_provider: str | None = None
    active_model: str | None = None
    active_provider: str | None = None
    detail: str


class _Route(BaseModel):
    model: str | None
    provider_id: str | None
    provider_name: str | None


async def _workspace_decision_route(runtime: Runtime, effective: Settings) -> _Route:
    selected = effective.decision_model
    if selected.startswith("provider/"):
        try:
            provider_id, raw_model = _registered_model_reference(selected)
        except ValueError:
            return _Route(
                model=llm_registry.normalize_decision_model(selected),
                provider_id=_WORKSPACE_PROVIDER_ID,
                provider_name=WORKSPACE_DECISION_PROVIDER,
            )
        provider = await store.get_llm_provider(runtime.sessionmaker, provider_id)
        if provider is not None:
            model = llm_registry.normalize_decision_model(
                raw_model,
                dialect=provider.dialect,
                api_mode=cast(llm_registry.ProviderApiMode, provider.api_mode),
            )
            return _Route(model=model, provider_id=str(provider.id), provider_name=provider.name)
        return _Route(
            model=llm_registry.normalize_decision_model(raw_model),
            provider_id=str(provider_id),
            provider_name="a deleted provider",
        )
    return _Route(
        model=llm_registry.normalize_decision_model(selected),
        provider_id=_WORKSPACE_PROVIDER_ID,
        provider_name=WORKSPACE_DECISION_PROVIDER,
    )


def classify_gate(calibrated: _Route, active: _Route) -> tuple[GateState, str]:
    """Classify calibration provenance. Missing evidence is never reported as compatible."""
    if llm_registry.is_floating_decision_model(
        active.model
    ) or llm_registry.is_floating_decision_model(calibrated.model):
        return (
            "floating",
            "The decision model is a floating reference, so its probabilities can drift "
            "from the calibrated thresholds.",
        )
    if not calibrated.model:
        return "unknown", "The artifact doesn't record which model it was calibrated on."
    if calibrated.model != active.model:
        return "mismatch", f"Calibrated on {calibrated.model}, but runs on {active.model}."
    if calibrated.provider_id is None or active.provider_id is None:
        return (
            "unknown",
            "The model matches, but the calibration provider isn't recorded, so the "
            "same model name may be served differently.",
        )
    if calibrated.provider_id != active.provider_id:
        return (
            "mismatch",
            f"Calibrated through {calibrated.provider_name}, but runs through "
            f"{active.provider_name}.",
        )
    return "verified", "Runs on the model and provider it was calibrated on."


async def _promoted_gate(
    runtime: Runtime, effective: Settings, promo: store.OptimizationPromotion
) -> GateCalibration:
    provider = None
    if promo.decision_provider_id is not None:
        provider = await store.get_llm_provider(runtime.sessionmaker, promo.decision_provider_id)
    pinned = llm_registry.normalize_decision_model(
        promo.resolved_decision_model,
        dialect=provider.dialect if provider is not None else None,
        api_mode=cast(llm_registry.ProviderApiMode, provider.api_mode)
        if provider is not None
        else "auto",
    )
    # Mirrors opt_runner.artifacts._resolve_promotion_decision_lm.
    if provider is not None:
        provider_id = str(provider.id)
        calibrated = _Route(model=pinned, provider_id=provider_id, provider_name=provider.name)
    else:
        missing = promo.decision_provider_id
        calibrated = _Route(
            model=pinned,
            provider_id=str(missing) if missing else None,
            provider_name="a deleted provider" if missing else None,
        )
    can_serve = (
        provider is not None
        and pinned is not None
        and not llm_registry.is_floating_decision_model(pinned)
    )
    active = (
        _Route(model=pinned, provider_id=str(provider.id), provider_name=provider.name)
        if can_serve and provider is not None
        else await _workspace_decision_route(runtime, effective)
    )
    state, detail = classify_gate(calibrated, active)
    return GateCalibration(
        state=state,
        source="promoted",
        calibrated_model=calibrated.model,
        calibrated_provider=calibrated.provider_name,
        active_model=active.model,
        active_provider=active.provider_name,
        detail=detail if state == "verified" else f"{detail} Using native DSPy defaults.",
    )


def _read_calibrated_model(path: Path) -> str | None:
    with suppress(OSError, ValueError):
        return read_skill_calibration(path).decision_model
    return None


async def _local_gate(
    runtime: Runtime, target: str, path: Path, effective: Settings
) -> GateCalibration:
    # Local skill calibrations record only the model; memory gates record neither.
    model = await asyncio.to_thread(_read_calibrated_model, path) if target == "skills" else None
    calibrated = _Route(
        model=llm_registry.normalize_decision_model(model), provider_id=None, provider_name=None
    )
    active = await _workspace_decision_route(runtime, effective)
    state, detail = classify_gate(calibrated, active)
    return GateCalibration(
        state=state,
        source="local",
        calibrated_model=calibrated.model,
        active_model=active.model,
        active_provider=active.provider_name,
        detail=f"{detail} Local gate files are not loaded by chat serving. "
        "Using native DSPy defaults.",
    )


async def _gate_calibration(
    runtime: Runtime,
    effective: Settings,
    target: str,
    promo: store.OptimizationPromotion | None,
    local_path: Path | None,
) -> GateCalibration:
    if promo is not None:
        return await _promoted_gate(runtime, effective, promo)
    if local_path is not None:
        return await _local_gate(runtime, target, local_path, effective)
    return GateCalibration(state="none", detail="No gate artifact is loaded.")


class WorkspaceSettingsStatus(BaseModel):
    database_configured: bool
    daytona_configured: bool
    daytona_image: str
    daytona_region: str | None
    daytona_idle_timeout_minutes: int
    daytona_max_lifetime_minutes: int
    storage_bucket: str
    llm_api_key_configured: bool
    llm_base_url: str | None
    bearer_auth_enabled: bool
    max_concurrent_turns_per_worker: int
    mlflow_tracking_uri: str | None
    mlflow_experiment: str
    optimized_program_path: str | None
    skill_selector_path: str | None
    memory_gate_path: str | None
    skill_selector_calibration: GateCalibration
    memory_gate_calibration: GateCalibration
    skills_count: int


class WorkspaceSettingsView(BaseModel):
    effective: WorkspaceSettingsFields
    defaults: WorkspaceSettingsFields
    overrides: dict[str, Any]
    status: WorkspaceSettingsStatus


class ModelCatalog(BaseModel):
    workspace_default: str
    catalog_status: Literal["ready", "unavailable", "unconfigured"]
    models: list[CatalogModel] = Field(default_factory=list)


async def _workspace_settings_view(
    runtime: Runtime, raw_overrides: dict[str, Any]
) -> WorkspaceSettingsView:
    overrides = _sanitize_overrides(raw_overrides)
    base = runtime.settings
    effective = _merge_settings(base, overrides)
    promotions = await store.list_active_optimization_promotions(runtime.sessionmaker)
    rlm_promo = promotions.get("rlm")
    skills_promo = promotions.get("skills")
    memory_promo = promotions.get("memory")
    return WorkspaceSettingsView(
        effective=_settings_fields(effective),
        defaults=_settings_fields(base),
        overrides=overrides,
        status=WorkspaceSettingsStatus(
            database_configured=bool(base.database_url),
            daytona_configured=bool(base.daytona_api_key.get_secret_value()),
            daytona_image=base.daytona_image,
            daytona_region=base.daytona_region,
            daytona_idle_timeout_minutes=base.daytona_idle_timeout_minutes,
            daytona_max_lifetime_minutes=base.daytona_max_lifetime_minutes,
            storage_bucket=base.s3_bucket,
            llm_api_key_configured=bool(base.llm_api_key.get_secret_value()),
            llm_base_url=_display_endpoint_url(base.llm_base_url),
            bearer_auth_enabled=base.api_bearer_token is not None
            and bool(base.api_bearer_token.get_secret_value()),
            max_concurrent_turns_per_worker=base.max_concurrent_turns_per_worker,
            mlflow_tracking_uri=_display_endpoint_url(base.mlflow_tracking_uri),
            mlflow_experiment=base.mlflow_experiment,
            optimized_program_path=(
                f"promoted:{rlm_promo.artifact_sha256[:12]}"
                if rlm_promo is not None
                else (str(base.optimized_program_path) if base.optimized_program_path else None)
            ),
            skill_selector_path=(
                f"promoted:{skills_promo.artifact_sha256[:12]}"
                if skills_promo is not None
                else None
            ),
            memory_gate_path=(
                f"promoted:{memory_promo.artifact_sha256[:12]}"
                if memory_promo is not None
                else None
            ),
            skill_selector_calibration=await _gate_calibration(
                runtime, effective, "skills", skills_promo, base.skill_selector_path
            ),
            memory_gate_calibration=await _gate_calibration(
                runtime, effective, "memory", memory_promo, base.memory_gate_path
            ),
            skills_count=len((await _skill_registry(runtime)).available_skills(base)),
        ),
    )


async def _gateway_model_labels(base_url: str, api_key: str) -> list[str]:
    base = httpx.URL(base_url)
    if (
        base.scheme not in {"http", "https"}
        or not base.host
        or base.userinfo
        or base.query
        or base.fragment
    ):
        raise ValueError("Invalid model gateway base URL")
    url = base.copy_with(raw_path=base.raw_path.rstrip(b"/") + b"/models")
    async with asyncio.timeout(5), httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
        response = await client.get(url, headers={"Authorization": f"Bearer {api_key}"})
        response.raise_for_status()
        payload = response.json()

    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("Invalid model catalog response")
    labels: set[str] = set()
    for entry in payload["data"]:
        if not isinstance(entry, dict) or not isinstance(label := entry.get("id"), str):
            continue
        if not label or any(char.isspace() or not char.isprintable() for char in label):
            continue
        model_type = entry.get("type")
        if (
            isinstance(model_type, str)
            and model_type
            and model_type not in {"language", "chat", "text"}
        ):
            continue
        architecture = entry.get("architecture")
        output = architecture.get("output_modalities") if isinstance(architecture, dict) else None
        if isinstance(output, list) and output and "text" not in output:
            continue
        labels.add(label)
    return sorted(labels, key=lambda label: (label.casefold(), label))


@router.get("/models")
async def list_models(runtime: RuntimeDep, response: Response, request: Request) -> ModelCatalog:
    effective = await _effective_settings(runtime)
    response.headers["Cache-Control"] = "private, no-store"
    models = []
    local_default = None
    if service := _local_chatgpt(request, runtime):
        try:
            plan = await asyncio.to_thread(service.status)
            models.extend(CatalogModel.model_validate(model) for model in plan["models"])
            local_default = plan["defaults"].get("primary")
        except (ValueError, chatgpt_plan.PlanError):
            with suppress(chatgpt_plan.PlanError):
                local_default = (await asyncio.to_thread(service.defaults)).get("primary")
    for provider in await store.list_llm_providers(runtime.sessionmaker):
        names = [model.id for model in cached_models(provider)]
        if provider.default_model:
            names.append(provider.default_model)
        for name in dict.fromkeys(names):
            models.append(
                CatalogModel(id=f"provider/{provider.id}/{name}", label=f"{provider.name} · {name}")
            )
    status: Literal["ready", "unavailable", "unconfigured"] = "unconfigured"
    if effective.llm_base_url:
        try:
            labels = await _gateway_model_labels(
                effective.llm_base_url, effective.llm_api_key.get_secret_value()
            )
            models.extend(CatalogModel(id=f"openai/{label}", label=label) for label in labels)
            status = "ready"
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError):
            status = "unavailable"
    return ModelCatalog(
        workspace_default=local_default or effective.llm_model,
        catalog_status="ready" if models else status,
        models=models,
    )


@router.get("/settings")
async def get_settings(runtime: RuntimeDep) -> WorkspaceSettingsView:
    overrides = await store.get_workspace_settings_overrides(runtime.sessionmaker)
    return await _workspace_settings_view(runtime, overrides)


@router.patch("/settings")
async def patch_settings(
    payload: WorkspaceSettingsPatch, runtime: RuntimeDep
) -> WorkspaceSettingsView:
    changes = {field: getattr(payload, field) for field in payload.model_fields_set}
    if any(
        chatgpt_plan.is_plan_model(changes.get(role))
        for role in (
            "llm_model",
            "sub_llm_model",
            "decision_model",
        )
    ):
        raise HTTPException(422, "Set ChatGPT plan models in local ChatGPT plan settings")
    if payload.decision_model is not None:
        try:
            await _validate_decision_model(runtime, payload.decision_model)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
    if changes:
        try:
            overrides = await store.update_workspace_settings_overrides(
                runtime.sessionmaker, changes
            )
        except store.OptimizationConflictError as error:
            raise HTTPException(409, str(error)) from error
    else:
        overrides = await store.get_workspace_settings_overrides(runtime.sessionmaker)
    return await _workspace_settings_view(runtime, overrides)


@router.delete("/settings")
async def reset_settings(runtime: RuntimeDep) -> WorkspaceSettingsView:
    overrides = await store.reset_workspace_settings_overrides(runtime.sessionmaker)
    return await _workspace_settings_view(runtime, overrides)
