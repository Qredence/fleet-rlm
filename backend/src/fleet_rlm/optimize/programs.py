"""The three programs that DSPy scores and improves: their cases, metric and optimizer."""

from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial, wraps
from typing import Any

import dspy
from dspy.experimental import ReAnchor

from .. import datasets, llm, memory, skills
from ..config import Settings
from ..evals import decision_value, memory_metric, rlm_metric, skill_metric, skill_sets
from ..optimize_runs import Job, ModelRole
from ..resources import bundled
from .cases import AgentCase, AgentCases, Run, case_loop
from .datasets import memory_examples, skill_examples

THREADS = 8
type Rows = Iterable[tuple[int, dict[str, Any]]]


@dataclass(frozen=True, slots=True)
class Work:
    """One program, ready to score and to improve."""

    program: dspy.Module
    lm: dspy.LM
    metric: Callable[..., Any]
    optimizer: dspy.GEPA | ReAnchor
    train: list[dspy.Example]
    validation: list[dspy.Example]
    held_out: list[dspy.Example]
    # What an optimizer may change, by name. The state is what chat loads.
    parameters: Callable[[Any], dict[str, Any]]
    state: Callable[[Any], dict[str, Any]]
    explain: Callable[[dspy.Example, Any, Any], str]


@contextmanager
def prepare(job: Job, settings: Settings, on_case: Callable[[], object]) -> Generator[Work]:
    if job.program == "agent":
        with case_loop() as run:
            yield _agent(job, settings, on_case, run)
    elif job.program == "skills":
        yield _skill_selector(job, settings, on_case)
    else:
        yield _memory_gate(job, settings, on_case)


def _counted(metric: Callable[..., Any], on_case: Callable[[], object]) -> Callable[..., Any]:
    @wraps(metric)
    def score(*args: Any) -> Any:
        if len(args) < 4:  # GEPA asks again for feedback on a predictor, after the case itself.
            on_case()
        return metric(*args)

    return score


def _lm(job: Job, settings: Settings, role: ModelRole) -> dspy.LM:
    if provider := job.providers.get(role):
        return llm.role_lm(provider)
    if role == "decision_model":
        return dspy.LM(settings.decision_model)
    return llm.settings_lm(settings, getattr(settings, role))


def _registry(job: Job, settings: Settings) -> skills.SkillRegistry:
    registry = skills.SkillRegistry.load(settings.skills_dir, fallback_to_bundled=True)
    return registry.with_installed(text.encode() for text in job.installed_skills)


def _agent(job: Job, settings: Settings, on_case: Callable[[], object], run: Run) -> Work:
    lm, sub_lm = _lm(job, settings, "llm_model"), _lm(job, settings, "sub_llm_model")
    # A repeated case must run again. A cached answer would only repeat the last score.
    lm.cache = sub_lm.cache = False
    examples, cases = agent_cases(enumerate(job.rows, 1), _registry(job, settings))
    train, validation, held_out = datasets.split_train_val_holdout(examples)
    metric = _counted(wraps(rlm_metric)(partial(rlm_metric, judge_lm=lm)), on_case)
    return Work(
        program=AgentCases(settings, sub_lm, cases, run, job.state),
        lm=lm,
        metric=metric,
        optimizer=dspy.GEPA(
            metric=metric,
            auto=job.budget,
            reflection_lm=lm,
            num_threads=THREADS,
            # Most cases never reach the fallback prompt. "all" skips a prompt that did not run,
            # while the default would spend every other round on it.
            component_selector="all",
            add_format_failure_as_feedback=True,
        ),
        train=train,
        validation=validation,
        held_out=held_out,
        parameters=lambda program: {
            name.removeprefix("rlm."): predictor.signature.instructions
            for name, predictor in program.named_predictors()
        },
        state=_agent_state,
        explain=lambda _example, _prediction, score: score.feedback,
    )


def _agent_state(program: AgentCases) -> dict[str, Any]:
    copy = program.rlm.deepcopy()
    copy.set_lm(None)  # type: ignore[arg-type]
    return copy.dump_state()


def agent_cases(
    rows: Rows, registry: skills.SkillRegistry
) -> tuple[list[dspy.Example], dict[str, AgentCase]]:
    """Read agent rows, and what each puts in its workspace."""
    module, folders = datasets.fixture_search_paths(bundled("eval_datasets") / "rlm.jsonl")
    known = registry.pin_names()
    examples: list[dspy.Example] = []
    cases: dict[str, AgentCase] = {}
    for index, raw in rows:
        place = f"Row:{index}"
        row = datasets.checked(datasets.RlmRow.model_validate, raw, location=place)
        datasets.checked(datasets.parse_verifier, row.verifier, location=f"{place}: verifier")
        case_id = row.id or f"row-{index}"
        if case_id in cases:
            raise ValueError(f"{place}: the ID {case_id!r} is used twice")
        if unknown := [name for name in row.skill_names if name not in known]:
            raise ValueError(f"{place}: unknown skill_names {unknown!r}")
        files, web = datasets.resolve_case_fixtures(
            datasets.CaseSpec(
                case_id,
                row.fixture_id,
                fixtures_module_path=module,
                fixtures_fallback_dirs=folders,
                input_files=row.input_files,
                web_fixtures=row.web_fixtures,
            )
        )
        cases[case_id] = AgentCase(
            files,
            web or {},
            skills=tuple(known[name] for name in dict.fromkeys(row.skill_names)),
            memories=list(row.memories or []),
            prior_turns=[turn.model_dump(exclude_none=True) for turn in row.prior_turns],
            project_instructions=row.project_instructions,
        )
        examples.append(
            dspy.Example(
                task=row.task,
                case_id=case_id,
                answer=row.answer or "",
                verifier=row.verifier,
                max_expected_actions=row.max_expected_actions,
                lineage=row.lineage,
                split=row.split,
            ).with_inputs("task", "case_id")
        )
    return examples, cases


def _gate(
    job: Job,
    lm: dspy.LM,
    metric: Callable[..., float],
    on_case: Callable[[], object],
    *,
    examples: list[dspy.Example],
    strata: tuple[str, ...],
    **gate: Any,
) -> Work:
    if job.kind == "optimize" and llm.is_floating_decision_model(lm.model):
        raise ValueError(
            f"Choose an exact decision model instead of {lm.model}. The thresholds "
            "would stop matching when it moves to a new release."
        )
    train, held_out = datasets.split_examples(
        examples, stratify_key=lambda example: tuple(example[name] for name in strata)
    )
    counted = _counted(metric, on_case)
    return Work(
        lm=lm,
        metric=counted,
        optimizer=ReAnchor(counted, num_threads=THREADS),
        train=train,
        validation=[],
        held_out=held_out,
        **gate,
    )


def _numbers(fields: Mapping[str, Mapping[str, Any]]) -> dict[str, float]:
    """Name each threshold, and each weight of a choice."""
    values = {}
    for name, config in fields.items():
        if "threshold" in config:
            values[f"{name} threshold"] = round(config["threshold"], 4)
        for option, weight in config.get("weights", {}).items():
            values[f"{name} weight of {option}"] = round(weight, 4)
    return values


def _skill_selector(job: Job, settings: Settings, on_case: Callable[[], object]) -> Work:
    lm = _lm(job, settings, "decision_model")
    registry = _registry(job, settings)
    thresholds = {}
    if job.state:
        saved = skills.SkillCalibration.model_validate(job.state)
        thresholds = saved.thresholds if saved.decision_model == lm.model else {}
    return _gate(
        job,
        lm,
        skill_metric,
        on_case,
        examples=skill_examples(enumerate(job.rows, 1), registry, settings),
        strata=("needs_skill", "expected_skill"),
        program=skills.SkillRouter(registry.available_skills(settings), thresholds),
        parameters=lambda router: _numbers(router.threshold_parameters()),
        state=lambda router: router.calibration(lm.model).model_dump(),
        explain=_explain_skills,
    )


def _names(chosen: Iterable[str]) -> str:
    return ", ".join(sorted(chosen)) or "none"


def _explain_skills(example: dspy.Example, prediction: Any, _score: float) -> str:
    expected, chosen, forbidden = skill_sets(example, prediction)
    text = f"Expected {_names(expected)}. Chose {_names(chosen)}."
    return f"{text} Must not choose {_names(forbidden)}." if forbidden else text


def _memory_gate(job: Job, settings: Settings, on_case: Callable[[], object]) -> Work:
    lm = _lm(job, settings, "decision_model")
    gate = dspy.Predict(memory.MemoryGate)
    if job.state and job.state["decision_model"] == lm.model:
        gate.load_state(job.state["gate"])
    return _gate(
        job,
        lm,
        memory_metric,
        on_case,
        examples=memory_examples(enumerate(job.rows, 1)),
        strata=("worth_saving", "action", "scope"),
        program=gate,
        parameters=lambda predictor: _numbers(predictor.fields),
        state=lambda predictor: {"decision_model": lm.model, "gate": predictor.dump_state()},
        explain=_explain_memory,
    )


def _explain_memory(example: dspy.Example, prediction: Any, _score: float) -> str:
    def describe(answer: Any) -> str:
        action = decision_value(answer.action)
        if not decision_value(answer.worth_saving) or action == "skip":
            return "skip"
        return f"{action} ({decision_value(answer.scope)})"

    return f"Expected {describe(example)}. Chose {describe(prediction)}."
