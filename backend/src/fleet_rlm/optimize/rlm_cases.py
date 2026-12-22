"""RLM experiment rules, case specs, and dataset provenance."""

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, NamedTuple

import dspy

from .. import datasets, rlm, skills
from ..opt_spec import WorkerSpec, canonical_json_sha256


def _example_skill_names(example: dspy.Example) -> tuple[str, ...]:
    raw = getattr(example, "skill_names", None) or ()
    return tuple(
        dict.fromkeys(cleaned for name in raw if (cleaned := str(name).removeprefix("@").strip()))
    )


def build_case_specs(
    examples: Sequence[dspy.Example],
    *,
    freeze_fixtures: bool = False,
) -> tuple[dict[str, datasets.CaseSpec], bool]:
    by_id: dict[str, datasets.CaseSpec] = {}
    any_web = False
    for index, example in enumerate(examples, 1):
        case_id = str(getattr(example, "case_id", None) or f"row-{index}")
        if case_id in by_id:
            raise ValueError(f"Duplicate RLM case ID: {case_id!r}")
        raw_mod_path = getattr(example, "fixtures_module_path", None)
        raw_fallback_dirs = getattr(example, "fixtures_fallback_dirs", None) or ()
        enable_web = bool(getattr(example, "enable_web_tools", False))
        any_web = any_web or enable_web
        spec = datasets.CaseSpec(
            case_id=case_id,
            fixture_id=getattr(example, "fixture_id", None),
            fixtures_module_path=Path(raw_mod_path) if raw_mod_path else None,
            fixtures_fallback_dirs=tuple(Path(p) for p in raw_fallback_dirs if p),
            input_files=dict(getattr(example, "input_files", None) or {}),
            web_fixtures=getattr(example, "web_fixtures", None),
            enable_web_tools=enable_web,
            enable_spawn_agent=bool(getattr(example, "enable_spawn_agent", True)),
            skill_names=_example_skill_names(example),
        )
        if freeze_fixtures and spec.fixture_id is not None:
            files, web = datasets.resolve_case_fixtures(spec)
            spec = replace(spec, fixture_id=None, input_files=files, web_fixtures=web)
        by_id[case_id] = spec
    return by_id, any_web


def with_case_id_inputs(examples: Sequence[dspy.Example]) -> list[dspy.Example]:
    wrapped: list[dspy.Example] = []
    for index, ex in enumerate(examples, 1):
        copied = ex.copy()
        if not getattr(copied, "case_id", None):
            copied.case_id = f"row-{index}"
        wrapped.append(copied.with_inputs(*rlm.INPUT_NAMES, "case_id"))
    return wrapped


def _bundled_support_digests() -> dict[str, str]:
    bundled = skills.SkillRegistry.load(skills.bundled_skills_dir()).pin_names()
    return {
        name: skills.skill_support_digest(files)
        for name, skill in bundled.items()
        if (files := skills.skill_support_files(skill))
    }


def _skill_support_digests(specs: Mapping[str, datasets.CaseSpec]) -> dict[str, str]:
    if not any(spec.skill_names for spec in specs.values()):
        return {}
    by_skill = _bundled_support_digests()
    support: dict[str, str] = {}
    for case_id, spec in specs.items():
        case_digests = {name: by_skill[name] for name in spec.skill_names if name in by_skill}
        if case_digests:
            support[case_id] = canonical_json_sha256(case_digests)
    return support


def _case_provenance_sha256(
    fields: Mapping[str, Any],
    *,
    instructions_sha256: str | None,
    fixtures_sha256: str | None,
    skill_support_sha256: str | None,
) -> str:
    payload: dict[str, Any] = {
        "example": fields,
        "instructions_sha256": instructions_sha256,
        "fixtures_sha256": fixtures_sha256,
    }
    if skill_support_sha256 is not None:
        payload["skill_support_sha256"] = skill_support_sha256
    return canonical_json_sha256(payload, allow_nan=True)


def dataset_provenance(
    examples: Sequence[dspy.Example],
    splits: Mapping[str, Sequence[dspy.Example]],
    specs: Mapping[str, datasets.CaseSpec],
) -> dict[str, Any]:
    """Digest these examples. `specs` may hold other cases too."""
    cases: dict[str, str] = {}
    fixtures: dict[str, str] = {}
    instructions: dict[str, str] = {}
    support = _skill_support_digests({str(ex.case_id): specs[str(ex.case_id)] for ex in examples})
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
        if not fields.get("project_instructions"):
            # Standalone cases keep the digests they had before projects added this input.
            fields.pop("project_instructions", None)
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
        cases[case_id] = _case_provenance_sha256(
            fields,
            instructions_sha256=instructions.get(case_id),
            fixtures_sha256=fixtures.get(case_id),
            skill_support_sha256=support.get(case_id),
        )
    return {
        "dataset_sha256": canonical_json_sha256({"cases": list(cases.values())}),
        "split_sha256": {
            name: canonical_json_sha256({"cases": [cases[str(ex.case_id)] for ex in split]})
            for name, split in splits.items()
        },
        "skill_instructions_sha256": instructions,
        "skill_support_sha256": support,
        "fixtures_sha256": fixtures,
    }


def repeat_holdout_examples(
    holdout: Sequence[dspy.Example],
    *,
    repeats: int,
    experimental: bool = False,
) -> list[dspy.Example]:
    repeated: list[dspy.Example] = []
    input_keys = (*rlm.INPUT_NAMES, "case_id")
    for index, ex in enumerate(holdout, 1):
        case_id = str(getattr(ex, "case_id", None) or f"row-{index}")
        for repeat in range(1, repeats + 1):
            copied = ex.copy()
            copied.case_id = case_id
            copied.eval_repeat = repeat
            if experimental:
                copied.verify_action_failure = True
                repeated.append(copied.with_inputs(*input_keys, "verify_action_failure"))
            else:
                repeated.append(copied.with_inputs(*input_keys))
    return repeated


def program_changed(student: dspy.Module, compiled: dspy.Module) -> bool:
    def state(program):
        return [
            (
                rlm.strip_dynamic_tool_docs(
                    str(getattr(getattr(p, "signature", None), "instructions", "") or "")
                ),
                list(getattr(p, "demos", []) or []),
            )
            for p in program.rlm.predictors()
        ]

    return state(student) != state(compiled)


class SplitUse(NamedTuple):
    """The splits an experiment may open, those that score its arms, and their name."""

    opened: tuple[str, ...]
    scored: tuple[str, ...]
    label: str


SPLIT_USE = {
    "baseline": SplitUse(("train", "val"), ("train", "val"), "development"),
    "search": SplitUse(("train", "val"), ("val",), "validation"),
    "compare": SplitUse(("holdout",), ("holdout",), "holdout"),
    "qualify": SplitUse(("train", "val", "holdout"), ("holdout",), "holdout"),
}


def runs_gepa(spec: WorkerSpec) -> bool:
    """A frozen candidate or a baseline run has nothing to compile."""
    return spec.candidate is None and spec.rlm_experiment != "baseline"


def check_experiment(spec: WorkerSpec) -> None:
    """Refuse options that would weaken the comparison this run is meant to make."""
    if spec.auto is not None and spec.max_metric_calls is not None:
        raise ValueError("Specify at most one of 'auto' and 'max_metric_calls'")
    if spec.holdout_repeats < 1:
        raise ValueError("holdout_repeats must be positive")
    if spec.candidate is None:
        if spec.search_report:
            raise ValueError("An independent comparison requires a JSON candidate artifact")
        return
    if spec.rlm_experiment not in {"compare", "qualify"} or spec.candidate.suffix != ".json":
        raise ValueError("Frozen evaluation requires a JSON candidate artifact")
    if spec.search_report and spec.allow_direct:
        raise ValueError("Frozen search evaluation requires an isolated branch")
    if spec.rlm_experiment == "qualify" and (
        not spec.search_report
        or spec.force
        or not spec.disable_cache
        or spec.auto
        or spec.max_metric_calls is not None
    ):
        raise ValueError("Use an isolated uncached run and a search report without budget or force")


@dataclass(frozen=True, slots=True)
class FrozenCandidate:
    """An exported program, kept as the exact bytes that a qualified run saves again."""

    artifact: bytes
    state: dict[str, Any]
    sha256: str


def read_candidate(path: Path) -> FrozenCandidate:
    artifact = path.read_bytes()
    state = json.loads(artifact)
    if not isinstance(state, dict):
        raise ValueError("Candidate artifact must contain a JSON object")
    return FrozenCandidate(artifact, state, hashlib.sha256(artifact).hexdigest())
