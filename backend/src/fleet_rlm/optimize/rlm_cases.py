"""RLM experiment settings, case specs, and dataset provenance."""

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

import dspy

from .. import opt_datasets, rlm
from ..opt_spec import ProgramKind, RlmIncumbent, canonical_json_sha256
from .offline import _OfflineWorkspaceProgram


def _build_case_specs(
    examples: Sequence[dspy.Example],
    *,
    freeze_fixtures: bool = False,
) -> tuple[dict[str, opt_datasets.CaseSpec], bool]:
    by_id: dict[str, opt_datasets.CaseSpec] = {}
    any_web = False
    for index, example in enumerate(examples, 1):
        case_id = str(getattr(example, "case_id", None) or f"row-{index}")
        if case_id in by_id:
            raise ValueError(f"Duplicate RLM case ID: {case_id!r}")
        raw_mod_path = getattr(example, "fixtures_module_path", None)
        raw_fallback_dirs = getattr(example, "fixtures_fallback_dirs", None) or ()
        enable_web = bool(getattr(example, "enable_web_tools", False))
        any_web = any_web or enable_web
        spec = opt_datasets.CaseSpec(
            case_id=case_id,
            fixture_id=getattr(example, "fixture_id", None),
            fixtures_module_path=Path(raw_mod_path) if raw_mod_path else None,
            fixtures_fallback_dirs=tuple(Path(p) for p in raw_fallback_dirs if p),
            input_files=dict(getattr(example, "input_files", None) or {}),
            web_fixtures=getattr(example, "web_fixtures", None),
            enable_web_tools=enable_web,
            enable_spawn_agent=bool(getattr(example, "enable_spawn_agent", True)),
        )
        if freeze_fixtures and spec.fixture_id is not None:
            files, web = opt_datasets.resolve_case_fixtures(spec)
            spec = replace(spec, fixture_id=None, input_files=files, web_fixtures=web)
        by_id[case_id] = spec
    return by_id, any_web


def _with_case_id_inputs(examples: Sequence[dspy.Example]) -> list[dspy.Example]:
    wrapped: list[dspy.Example] = []
    for index, ex in enumerate(examples, 1):
        copied = ex.copy()
        if not getattr(copied, "case_id", None):
            copied.case_id = f"row-{index}"
        wrapped.append(
            copied.with_inputs(
                "task", "files_manifest", "memories", "active_skills", "prior_turns", "case_id"
            )
        )
    return wrapped


def _dataset_provenance(
    examples: Sequence[dspy.Example],
    splits: Mapping[str, Sequence[dspy.Example]],
    specs: Mapping[str, opt_datasets.CaseSpec],
) -> dict[str, Any]:
    cases: dict[str, str] = {}
    fixtures: dict[str, str] = {}
    instructions: dict[str, str] = {}
    for example in examples:
        case_id = str(example.case_id)
        spec = specs[case_id]
        fields = example.toDict()
        for key in (
            "fixtures_module_path",
            "fixtures_fallback_dirs",
            "input_files",
            "web_fixtures",
        ):
            fields.pop(key, None)
        context = str(fields.pop("active_skills", "") or "")
        if context:
            instructions[case_id] = hashlib.sha256(context.encode()).hexdigest()
        if spec.input_files or spec.web_fixtures is not None:
            fixtures[case_id] = canonical_json_sha256(
                {
                    "files": {
                        path: hashlib.sha256(content).hexdigest()
                        for path, content in spec.input_files.items()
                    },
                    "web": spec.web_fixtures,
                },
                allow_nan=True,
            )
        cases[case_id] = canonical_json_sha256(
            {
                "example": fields,
                "instructions_sha256": instructions.get(case_id),
                "fixtures_sha256": fixtures.get(case_id),
            },
            allow_nan=True,
        )
    return {
        "dataset_sha256": canonical_json_sha256({"cases": list(cases.values())}),
        "split_sha256": {
            name: canonical_json_sha256({"cases": [cases[str(ex.case_id)] for ex in split]})
            for name, split in splits.items()
        },
        "skill_instructions_sha256": instructions,
        "fixtures_sha256": fixtures,
    }


def _repeat_holdout_examples(
    holdout: Sequence[dspy.Example],
    *,
    repeats: int,
    include_case_id: bool,
    experimental: bool = False,
) -> list[dspy.Example]:
    repeated: list[dspy.Example] = []
    input_keys = (
        (
            "task",
            "files_manifest",
            "memories",
            "active_skills",
            "prior_turns",
            "case_id",
            "eval_repeat",
        )
        if include_case_id
        else ("task", "files_manifest", "memories", "active_skills", "prior_turns")
    )
    for index, ex in enumerate(holdout, 1):
        case_id = str(getattr(ex, "case_id", None) or f"row-{index}")
        for repeat in range(1, repeats + 1):
            copied = ex.copy()
            copied.case_id = case_id
            copied.eval_repeat = repeat
            if experimental and include_case_id:
                copied.verify_action_failure = True
                repeated.append(copied.with_inputs(*input_keys, "verify_action_failure"))
            else:
                repeated.append(copied.with_inputs(*input_keys))
    return repeated


def _program_changed(student: dspy.Module, compiled: dspy.Module) -> bool:
    def state(program):
        module = program.rlm if isinstance(program, _OfflineWorkspaceProgram) else program
        return getattr(module, "module_src", None), [
            (
                rlm.strip_dynamic_tool_docs(
                    str(getattr(getattr(p, "signature", None), "instructions", "") or "")
                ),
                list(getattr(p, "demos", []) or []),
            )
            for p in module.predictors()
        ]

    return state(student) != state(compiled)


@dataclass(frozen=True, slots=True)
class RlmExperiment:
    mode: Literal["qualify", "baseline", "search", "compare"] = "qualify"
    objective: Literal["strict", "graded"] = "strict"
    variant: Literal["standard", "diagnostic", "guided"] = "diagnostic"
    frontier: Literal["instance", "hybrid"] = "instance"
    candidate: Path | None = None
    search_report: Path | None = None
    component_selector: Literal["default", "action"] = "default"

    @property
    def objective_version(self) -> str:
        return f"{self.objective}-v1"

    def cases(self, splits: Mapping[str, list[dspy.Example]]) -> list[dspy.Example]:
        if self.mode == "baseline":
            return [*splits["train"], *splits["val"]]
        return splits["val" if self.mode == "search" else "holdout"]

    def fixture_splits(
        self, splits: Mapping[str, list[dspy.Example]]
    ) -> Mapping[str, list[dspy.Example]]:
        if self.mode in {"baseline", "search"}:
            return {"train": splits["train"], "val": splits["val"]}
        if self.mode == "compare":
            return {"holdout": splits["holdout"]}
        return splits

    def validate(
        self,
        program_kind: ProgramKind,
        incumbent: RlmIncumbent | None,
        repeats: int,
        auto: str | None,
        budget: int | None,
        force: bool,
        disable_cache: bool,
        allow_direct: bool,
    ) -> None:
        if auto is not None and budget is not None:
            raise ValueError("Specify at most one of 'auto' and 'max_metric_calls'")
        if repeats < 1:
            raise ValueError("holdout_repeats must be positive")
        if program_kind != "rlm" and (incumbent is not None or self != RlmExperiment()):
            raise ValueError("Incumbent snapshots and experiments require the RLM program")
        if self.objective != "strict" and (self.objective != "graded" or self.mode != "search"):
            raise ValueError("Graded scoring requires --search-only")
        if self.candidate is None:
            if self.mode == "compare" or self.search_report:
                raise ValueError("An independent comparison requires a JSON candidate artifact")
            return
        if self.mode not in {"compare", "qualify"} or self.candidate.suffix != ".json":
            raise ValueError("Frozen evaluation requires a JSON candidate artifact")
        if self.search_report and allow_direct:
            raise ValueError("Frozen search evaluation requires an isolated branch")
        if self.mode == "qualify" and (
            not self.search_report or force or not disable_cache or auto or budget is not None
        ):
            raise ValueError(
                "Use an isolated uncached run and a search report without budget or force"
            )

    def read_candidate(self) -> tuple[dict[str, Any] | None, bytes | None, str | None]:
        if self.candidate is None:
            return None, None, None
        artifact = self.candidate.read_bytes()
        state = json.loads(artifact)
        if not isinstance(state, dict):
            raise ValueError("Candidate artifact must contain a JSON object")
        return state, artifact, hashlib.sha256(artifact).hexdigest()
