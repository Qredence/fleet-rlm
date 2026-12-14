"""Shared job options, worker inputs and frozen RLM identity."""

import hashlib
import json
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

type RoleName = Literal["root_lm", "sub_lm", "reflection_lm", "judge_lm", "decision_lm"]
type OptimizationTarget = Literal["rlm", "skills", "memory"]
# Keep the existing inline enum in the public OpenAPI request schema.
ProgramKind = Literal["rlm", "flex"]

Sha256 = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


def canonical_json_sha256(value: dict[str, Any], *, allow_nan: bool = False) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=allow_nan)
    return hashlib.sha256(payload.encode()).hexdigest()


class IncumbentIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    version: Literal[1]
    source: Literal["promotion", "configured", "default"]
    promotion_id: UUID | None = None
    artifact_sha256: Sha256 | None = None
    state_sha256: Sha256

    @model_validator(mode="after")
    def check_promotion(self) -> Self:
        promoted = self.source == "promotion"
        if promoted != (self.promotion_id is not None) or promoted != (
            self.artifact_sha256 is not None
        ):
            raise ValueError("Incumbent promotion metadata is inconsistent")
        return self


class RlmIncumbent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    identity: IncumbentIdentity
    state: dict[str, Any]

    @model_validator(mode="after")
    def check_state(self) -> Self:
        if self.identity.state_sha256 != canonical_json_sha256(self.state):
            raise ValueError("Incumbent program state digest does not match admission")
        return self


def snapshot(
    state: dict[str, Any],
    *,
    source: Literal["promotion", "configured", "default"],
    promotion_id: UUID | None = None,
    artifact_sha256: str | None = None,
) -> RlmIncumbent:
    return RlmIncumbent(
        identity=IncumbentIdentity(
            version=1,
            source=source,
            promotion_id=promotion_id,
            artifact_sha256=artifact_sha256,
            state_sha256=canonical_json_sha256(state),
        ),
        state=state,
    )


class _Options(BaseModel):
    program_kind: ProgramKind = "rlm"
    rlm_experiment: Literal["qualify", "baseline", "search", "compare"] = "qualify"
    gepa_component_selector: Literal["default", "action"] = "default"
    comparison_job_id: UUID | None = None
    train_ratio: float | None = None
    val_ratio: float | None = None
    seed: int = 0
    auto: Literal["light", "medium", "heavy"] | None = None
    max_metric_calls: int | None = None
    holdout_repeats: int = 3
    disable_cache: bool = True
    local_interpreter: bool = False
    num_threads: int | None = None
    limit: int = 200
    force: bool = False
    reflection_lm: str | None = None
    judge_lm: str | None = None


class JobOptions(_Options):
    """Admission limits for supervised jobs. Local CLI runs retain their own budgets."""

    train_ratio: float | None = Field(default=None, gt=0.0, lt=1.0)
    val_ratio: float | None = Field(default=None, gt=0.0, lt=1.0)
    seed: int = Field(default=0, ge=0, le=100_000)
    max_metric_calls: int | None = Field(default=None, ge=1, le=2000)
    holdout_repeats: int = Field(default=3, ge=1, le=20)
    num_threads: int | None = Field(default=None, ge=1, le=32)
    limit: int = Field(default=200, ge=3, le=2000)


class WorkerSpec(_Options, extra="forbid", hide_input_in_errors=True):
    """CLI and supervised workers execute the same validated inputs."""

    target: OptimizationTarget
    dataset: Path | None = None
    output: Path | None = None
    log_dir: Path | None = None
    progress_file: Path | None = None
    report_file: Path | None = None
    credentials_file: Path | None = None
    database_url_file: Path | None = None
    database_url: str | None = Field(default=None, exclude=True, repr=False)
    allow_direct: bool = False
    incumbent_file: Path | None = None
    candidate: Path | None = None
    search_report: Path | None = None
    gepa_variant: Literal["standard", "diagnostic", "guided"] = "diagnostic"
    gepa_objective: Literal["strict", "graded"] = "strict"
    gepa_frontier: Literal["instance", "hybrid"] = "instance"

    @model_validator(mode="after")
    def check_inputs(self) -> Self:
        native = self.target == "rlm" and self.program_kind == "rlm"
        if self.dataset is None:
            if self.target != "rlm":
                raise ValueError(f"--dataset is required for --target {self.target}")
            if not (self.database_url or self.database_url_file):
                raise ValueError("Provide --dataset, --database-url or --database-url-file")
        if self.incumbent_file and not native:
            raise ValueError("--incumbent-file requires --target rlm --program rlm")
        if (self.rlm_experiment != "qualify" or self.candidate) and (
            not native or self.dataset is None
        ):
            raise ValueError("RLM experiments require a native RLM and an explicit dataset")
        if (self.rlm_experiment == "compare" or self.comparison_job_id) and not self.candidate:
            raise ValueError("Frozen comparison requires a verified candidate")
        if self.gepa_component_selector != "default" and (
            not native or self.rlm_experiment == "baseline" or self.candidate
        ):
            raise ValueError("--gepa-component-selector action requires native RLM compilation")
        if self.gepa_objective == "graded" and self.rlm_experiment != "search":
            raise ValueError("--gepa-objective graded requires --search-only")
        if self.rlm_experiment == "search" and self.max_metric_calls is None:
            raise ValueError("--search-only requires an explicit --max-metric-calls")
        return self
