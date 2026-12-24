"""Score or improve one of Fleet's programs, and choose the version chats use."""

import asyncio
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Form, HTTPException, UploadFile
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import undefer, undefer_group

from .. import datasets, llm, optimize_runs
from .. import db as store
from ..config import Settings
from ..runtime import Runtime
from ..tracing import experiment_link
from .dependencies import DbDep, DisplayName, RuntimeDep
from .models import effective_settings, request_decision_lm

router = APIRouter(prefix="/optimize", tags=["optimize"])

_PROGRAMS: tuple[store.ProgramName, ...] = ("agent", "skills", "memory")
_RUNS = 100


class DatasetView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    program: store.ProgramName
    name: str


class RunView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    program: store.ProgramName
    kind: store.OptimizationKind
    dataset: str
    settings: dict[str, Any]
    status: store.RunStatus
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


class Overview(BaseModel):
    models: dict[store.ProgramName, str]  # What chats run each program on.
    ignored: list[store.ProgramName]  # Versions in use that were tuned for another model.
    datasets: list[DatasetView]
    runs: list[RunView]


class StartRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    program: store.ProgramName
    kind: store.OptimizationKind
    budget: optimize_runs.Budget = "light"
    dataset_id: UUID | None = None  # Without one, the cases that ship with Fleet.
    model: str | None = None


class VersionChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: UUID | None  # Null goes back to Fleet's default.


@router.get("")
async def overview(runtime: RuntimeDep, db: DbDep) -> Overview:
    effective = await effective_settings(runtime)
    await store.fail_silent_optimizations(db)
    await db.commit()
    run = store.OptimizationRun
    recent = await db.scalars(
        select(run).order_by(run.active.desc(), run.created_at.desc()).limit(_RUNS)
    )
    tuned = await db.execute(
        select(run.program, run.state["decision_model"].astext.label("model")).where(
            run.active, run.program != "agent"
        )
    )
    return Overview(
        models={
            program: getattr(effective, optimize_runs.model_role(program)) for program in _PROGRAMS
        },
        ignored=await _ignored(runtime, effective, {row.program: row.model for row in tuned}),
        datasets=[
            DatasetView.model_validate(row)
            for row in await db.scalars(select(store.Dataset).order_by(store.Dataset.name))
        ],
        runs=sorted(map(RunView.model_validate, recent), key=lambda row: row.id, reverse=True),
    )


async def _ignored(
    runtime: Runtime, effective: Settings, tuned: dict[store.ProgramName, str]
) -> list[store.ProgramName]:
    if not tuned:
        return []
    try:
        model = (await request_decision_lm(runtime, effective)).model
    except HTTPException:  # The provider is gone, so chats have no decision model.
        model = None
    return [program for program, tuned_for in tuned.items() if tuned_for != model]


@router.get("/runs/{run_id}")
async def report(run_id: UUID, runtime: RuntimeDep, db: DbDep) -> RunReport:
    run = await db.get(store.OptimizationRun, run_id, options=[undefer_group("report")])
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
                store.Dataset, payload.dataset_id, options=[undefer(store.Dataset.rows)]
            )
        if saved is None or saved.program != payload.program:
            raise HTTPException(404, "Dataset not found")
        name, rows = saved.name, saved.rows
    effective = await effective_settings(runtime)
    request = optimize_runs.Request(
        **payload.model_dump(exclude={"dataset_id"}), dataset=name, rows=rows
    )
    try:
        run_id, job = await optimize_runs.start(runtime.sessionmaker, effective, request)
    except store.OptimizationBusyError as error:
        raise HTTPException(409, str(error)) from error
    except (ValueError, llm.CredentialEncryptionError) as error:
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
    if not await store.finish_optimization(db, run_id, "cancelled"):
        raise HTTPException(409, "This optimization is not running")
    await db.commit()


@router.put("/versions/{program}", status_code=204)
async def choose_version(program: store.ProgramName, payload: VersionChoice, db: DbDep) -> None:
    if not await store.use_version(db, program, payload.run_id):
        raise HTTPException(409, "This run has no version to use")
    await db.commit()


@router.post("/datasets", status_code=201, max_body_size=datasets.MAX_DATASET_BYTES + 64 * 1024)
async def upload(
    file: UploadFile,
    program: Annotated[store.ProgramName, Form()],
    name: Annotated[DisplayName, Form()],
    db: DbDep,
) -> DatasetView:
    try:
        rows = await asyncio.to_thread(optimize_runs.read_rows, program, await file.read())
    except datasets.DatasetValidationError as error:
        raise HTTPException(422, str(error)) from error
    saved = store.Dataset(program=program, name=name, rows=rows)
    db.add(saved)
    try:
        await db.commit()
    except IntegrityError as error:
        raise HTTPException(409, "A dataset with this name already exists") from error
    return DatasetView.model_validate(saved)


@router.delete("/datasets/{dataset_id}", status_code=204)
async def remove_dataset(dataset_id: UUID, db: DbDep) -> None:
    saved = await db.get(store.Dataset, dataset_id)
    if saved is None:
        raise HTTPException(404, "Dataset not found")
    await db.delete(saved)
    await db.commit()
