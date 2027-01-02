"""Score or improve one of Fleet's programs, and choose the version chats use."""

import asyncio
from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import undefer, undefer_group

from fleet_rlm.api.deps import DbDep, DisplayName, RuntimeDep, skill_registry
from fleet_rlm.config import Settings
from fleet_rlm.db import models as db_models
from fleet_rlm.db import optimize
from fleet_rlm.llm import catalog, credentials, factory
from fleet_rlm.llm.access import effective_settings, open_decision_lm
from fleet_rlm.memory.module import memory_calibration_applies
from fleet_rlm.optimize import datasets as optimize_datasets
from fleet_rlm.optimize import jobs as optimize_runs
from fleet_rlm.runtime import Runtime
from fleet_rlm.skills.router import skill_calibration_applies
from fleet_rlm.tracing import experiment_link

router = APIRouter(prefix="/optimize", tags=["optimize"])

_PROGRAMS: tuple[db_models.ProgramName, ...] = ("agent", "skills", "memory")
_RUNS = 100


class DatasetView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    program: db_models.ProgramName
    name: str


class RunView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    program: db_models.ProgramName
    kind: db_models.OptimizationKind
    dataset: str
    settings: dict[str, Any]
    status: db_models.RunStatus
    progress: dict[str, Any]
    scores: dict[str, float]
    active: bool
    error: str | None
    created_at: datetime
    finished_at: datetime | None


class RunReport(RunView):
    cases: list[dict[str, Any]]
    changes: list[dict[str, Any]]
    mlflow_url: str | None


type IgnoreReason = Literal["model_mismatch", "invalid_calibration", "model_unavailable"]


class Overview(BaseModel):
    models: dict[db_models.ProgramName, str]  # What chats run each program on.
    ignored: list[db_models.ProgramName]  # Versions in use that chats do not apply.
    ignored_reasons: dict[db_models.ProgramName, IgnoreReason]
    datasets: list[DatasetView]
    runs: list[RunView]


class StartRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    program: db_models.ProgramName
    kind: db_models.OptimizationKind
    budget: optimize_runs.Budget = "light"
    dataset_id: UUID | None = None  # Without one, the cases that ship with Fleet.
    model: str | None = None


class VersionChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: UUID | None  # Null goes back to Fleet's default.


@router.get("")
async def overview(runtime: RuntimeDep) -> Overview:
    effective = await effective_settings(runtime)
    async with runtime.sessionmaker() as db:
        await optimize.fail_silent_optimizations(db)
        await db.commit()
        run = db_models.OptimizationRun
        recent = await db.scalars(
            select(run).order_by(run.active.desc(), run.created_at.desc()).limit(_RUNS)
        )
        runs = sorted(map(RunView.model_validate, recent), key=lambda row: row.id, reverse=True)
        datasets_list = [
            DatasetView.model_validate(row)
            for row in await db.scalars(select(db_models.Dataset).order_by(db_models.Dataset.name))
        ]
        states = await optimize.active_versions(db, "skills", "memory")
    # Connection is returned before `_ignored` opens its own sessions.
    reasons = await _ignored(runtime, effective, states)
    return Overview(
        models={
            program: getattr(effective, optimize_runs.model_role(program)) for program in _PROGRAMS
        },
        ignored=list(reasons),
        ignored_reasons=reasons,
        datasets=datasets_list,
        runs=runs,
    )


async def _calibration_applies(
    runtime: Runtime,
    effective: Settings,
    program: db_models.ProgramName,
    state: db_models.JsonObject | None,
    model: str,
) -> bool:
    if program == "memory":
        return memory_calibration_applies(state, model)
    if program == "skills":
        registry = await skill_registry(runtime)
        return skill_calibration_applies(state, model, registry.available_skills(effective))
    return True


async def _ignored(
    runtime: Runtime,
    effective: Settings,
    states: Mapping[db_models.ProgramName, db_models.JsonObject | None],
) -> dict[db_models.ProgramName, IgnoreReason]:
    if not states:
        return {}
    try:
        async with open_decision_lm(runtime, effective) as decision_lm:
            model = decision_lm.model
    except (
        HTTPException,
        ValueError,
        catalog.EndpointValidationError,
        credentials.CredentialEncryptionError,
    ):  # The provider is unavailable, so chats have no usable decision model.
        model = None
    if model is None or factory.is_floating_decision_model(model):
        return dict.fromkeys(states, "model_unavailable")
    reasons: dict[db_models.ProgramName, IgnoreReason] = {}
    for program, state in states.items():
        tuned_model = state.get("decision_model") if state else None
        if isinstance(tuned_model, str) and tuned_model and tuned_model != model:
            reasons[program] = "model_mismatch"
        elif not await _calibration_applies(runtime, effective, program, state, model):
            reasons[program] = "invalid_calibration"
    return reasons


@router.get("/runs/{run_id}")
async def report(run_id: UUID, runtime: RuntimeDep, db: DbDep) -> RunReport:
    run = await db.get(db_models.OptimizationRun, run_id, options=[undefer_group("report")])
    if run is None:
        raise HTTPException(404, "Optimization not found")
    return RunReport(
        **RunView.model_validate(run).model_dump(),
        cases=run.cases,
        changes=run.changes,
        mlflow_url=experiment_link(
            runtime.settings.mlflow_tracking_uri,
            runtime.mlflow_optimization_experiment_id,
            "runs/",
            run.mlflow_run_id,
        ),
    )


@router.post("/runs", status_code=201)
async def start(payload: StartRun, runtime: RuntimeDep) -> UUID:
    if payload.dataset_id is None:
        name = optimize_runs.BUILTIN
        rows = await asyncio.to_thread(optimize_runs.builtin_rows, payload.program)
    else:
        async with runtime.sessionmaker() as db:
            saved = await db.get(
                db_models.Dataset, payload.dataset_id, options=[undefer(db_models.Dataset.rows)]
            )
        if saved is None or saved.program != payload.program:
            raise HTTPException(404, "Dataset not found")
        name, rows = saved.name, saved.rows
    effective = await effective_settings(runtime)
    request = optimize_runs.Request(
        **payload.model_dump(exclude={"dataset_id"}), dataset=name, rows=rows
    )
    try:
        run_id, job = await optimize_runs.start(
            runtime.sessionmaker, effective, request, base_settings=runtime.settings
        )
    except db_models.OptimizationBusyError as error:
        raise HTTPException(409, str(error)) from error
    except (ValueError, credentials.CredentialEncryptionError) as error:
        raise HTTPException(422, str(error)) from error
    task = asyncio.create_task(
        optimize_runs.supervise(runtime.sessionmaker, effective, run_id, job)
    )
    runtime.optimizations.add(task)
    task.add_done_callback(runtime.optimizations.discard)
    return run_id


@router.post("/runs/{run_id}/cancel", status_code=204)
async def cancel(run_id: UUID, db: DbDep) -> None:
    """Close the run. Its process notices within seconds and stops."""
    if not await optimize.finish_optimization(db, run_id, "cancelled"):
        raise HTTPException(409, "This optimization is not running")
    await db.commit()


@router.put("/versions/{program}", status_code=204)
async def choose_version(program: db_models.ProgramName, payload: VersionChoice, db: DbDep) -> None:
    if not await optimize.use_version(db, program, payload.run_id):
        raise HTTPException(409, "This run has no version to use")
    await db.commit()


@router.post(
    "/datasets",
    status_code=201,
    max_body_size=optimize_datasets.MAX_DATASET_BYTES + 64 * 1024,
    form_limits={"max_files": 1, "max_fields": 4, "max_part_size": 64 * 1024},
)
async def upload(
    file: Annotated[UploadFile, File()],
    program: Annotated[db_models.ProgramName, Form()],
    name: Annotated[DisplayName, Form()],
    runtime: RuntimeDep,
) -> DatasetView:
    try:
        rows = await asyncio.to_thread(optimize_datasets.read_dataset, await file.read(), program)
    except optimize_datasets.DatasetValidationError as error:
        raise HTTPException(422, str(error)) from error
    saved = db_models.Dataset(program=program, name=name, rows=rows)
    try:
        async with runtime.sessionmaker.begin() as db:
            db.add(saved)
    except IntegrityError as error:
        raise HTTPException(409, "A dataset with this name already exists") from error
    return DatasetView.model_validate(saved)


@router.delete("/datasets/{dataset_id}", status_code=204)
async def remove_dataset(dataset_id: UUID, db: DbDep) -> None:
    saved = await db.get(db_models.Dataset, dataset_id)
    if saved is None:
        raise HTTPException(404, "Dataset not found")
    await db.delete(saved)
    await db.commit()
