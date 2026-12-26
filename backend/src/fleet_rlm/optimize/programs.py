"""The three programs that DSPy scores and improves: their cases, metric and optimizer."""

from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cache, partial, wraps
from importlib.metadata import version
from runpy import run_path
from typing import Any

import dspy
from dspy.experimental import ReAnchor
from dspy.teleprompt.gepa import InstructionProposer

from .. import datasets, llm, memory, skills
from ..config import Settings
from ..evals import decision_value, memory_metric, rlm_metric, skill_metric, skill_sets
from ..optimize_runs import Job, ModelRole
from ..resources import bundled
from .cases import AgentCase, AgentCases, Run, case_loop

THREADS = 8
type Rows = Iterable[dict[str, Any]]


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
        with case_loop(settings) as run:
            yield _agent(job, settings, on_case, run)
    elif job.program == "skills":
        yield _skill_selector(job, settings, on_case)
    else:
        yield _memory_gate(job, settings, on_case)


def _counted(metric: Callable[..., Any], on_case: Callable[[], object]) -> Callable[..., Any]:
    @wraps(metric)
    def score(*args: Any, **kwargs: Any) -> Any:
        pred_name = args[3] if len(args) > 3 else kwargs.get("pred_name")
        if pred_name is None:  # GEPA asks again for feedback on a predictor, after the case itself.
            on_case()
        return metric(*args, **kwargs)

    return score


def _lm(job: Job, settings: Settings, role: ModelRole) -> dspy.LM:
    if provider := job.providers.get(role):
        return llm.role_lm(provider)
    if role == "decision_model":
        return dspy.LM(settings.decision_model)
    return llm.settings_lm(settings, getattr(settings, role))


def _registry(job: Job, settings: Settings) -> skills.SkillRegistry:
    registry = skills.SkillRegistry.load(settings.skills_dir, fallback_to_bundled=True)
    return registry.with_installed(job.installed_skills)


def _agent(job: Job, settings: Settings, on_case: Callable[[], object], run: Run) -> Work:
    lm, sub_lm = _lm(job, settings, "llm_model"), _lm(job, settings, "sub_llm_model")
    # A repeated case must run again. A cached answer would only repeat the last score.
    lm.cache = sub_lm.cache = False
    examples, cases = agent_cases(job.rows, _registry(job, settings))
    train, validation, held_out = datasets.split_cases(job.program, examples)
    metric = _counted(wraps(rlm_metric)(partial(rlm_metric, judge_lm=lm)), on_case)
    # DSPy's shortest budget, light, scores more than 700 answers however few the cases are.
    budget: dict[str, Any] = (
        {"max_metric_calls": 100 + 5 * len(validation)}
        if job.budget == "quick"
        else {"auto": job.budget}
    )
    return Work(
        program=AgentCases(settings, sub_lm, cases, run, job.state),
        lm=lm,
        metric=metric,
        optimizer=dspy.GEPA(
            metric=metric,
            **budget,
            reflection_lm=lm,
            instruction_proposer=InstructionProposer(truncate_history_outputs=True),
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
        explain=_explain_agent,
    )


def _explain_agent(example: dspy.Example, _prediction: Any, score: Any) -> str:
    if example.refused_check is None:
        return score.feedback
    return (
        "A check in this case is not valid and may not do what it says. "
        f"{example.refused_check}. Correct the file and upload it again. {score.feedback}"
    )


def _agent_state(program: AgentCases) -> dict[str, Any]:
    copy = program.rlm.deepcopy()
    copy.set_lm(None)  # type: ignore[arg-type]
    return {**copy.dump_state(), "dspy_version": version("dspy")}


def agent_cases(
    rows: Rows, registry: skills.SkillRegistry
) -> tuple[list[dspy.Example], dict[str, AgentCase]]:
    """Read agent rows, and what each puts in its workspace."""
    known = registry.pin_names()
    examples: list[dspy.Example] = []
    cases: dict[str, AgentCase] = {}
    for index, raw in enumerate(rows, 1):
        place = f"Row:{index}"
        row, refused_check = datasets.read_saved_case(raw, location=place)
        case_id = row.id or f"row-{index}"
        if case_id in cases:
            raise ValueError(f"{place}: the ID {case_id!r} is used twice")
        if unknown := [name for name in row.skill_names if name not in known]:
            raise ValueError(f"{place}: unknown skill_names {unknown!r}")
        recorded = _recorded(row.fixture_id, place) if row.fixture_id else {}
        cases[case_id] = AgentCase(
            {**(recorded.get("files") or {}), **row.input_files},
            row.web_fixtures or recorded.get("web") or {},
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
                refused_check=refused_check,
                max_expected_actions=row.max_expected_actions,
                lineage=row.lineage,
                split=row.split,
            ).with_inputs("task", "case_id")
        )
    return examples, cases


@cache
def _recordings() -> Callable[[str], dict[str, Any]]:
    return run_path(str(bundled("eval_datasets") / "fixtures.py"))["get_case_fixtures"]


def _recorded(fixture_id: str, place: str) -> dict[str, Any]:
    """The files and web pages that Fleet's own cases name by ID."""
    try:
        return _recordings()(fixture_id)
    except KeyError:
        raise ValueError(f"{place}: unknown fixture_id {fixture_id!r}") from None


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
    train, held_out = datasets.split_cases(
        job.program, examples, kind=lambda example: tuple(example[name] for name in strata)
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


def skill_examples(
    rows: Rows, registry: skills.SkillRegistry, settings: Settings
) -> list[dspy.Example]:
    """Read skill rows, with the task formatted as chat formats it."""
    known = registry.label_names(settings)
    examples = []
    for index, raw in enumerate(rows, 1):
        place = f"Row:{index}"
        row = datasets.checked(datasets.SkillRow.model_validate, raw, location=place)
        labels = row.labels(known, location=place)
        prior_turns = [turn.model_dump(exclude_none=True) for turn in row.prior_turns]
        files = [file.model_dump() for file in row.workspace_files]
        primary = [labels.primary] if labels.primary else []
        expected = list(dict.fromkeys([*labels.pinned, *primary, *labels.secondary]))
        examples.append(
            dspy.Example(
                task=skills.format_selector_task(
                    row.task,
                    prior_turns,
                    files=files,
                    project=row.project,
                    pins=labels.pinned,
                    settings=settings,
                ),
                raw_task=row.task,
                prior_turns=prior_turns,
                workspace_files=files,
                project=row.project,
                needs_skill=bool(expected),
                expected_skill=labels.primary,
                expected_skills=expected,
                pinned_skills=labels.pinned,
                forbidden_skills=labels.forbidden,
                lineage=row.lineage,
                split=row.split,
            ).with_inputs("task")
        )
    return examples


def _skill_selector(job: Job, settings: Settings, on_case: Callable[[], object]) -> Work:
    lm = _lm(job, settings, "decision_model")
    registry = _registry(job, settings)
    available = registry.available_skills(settings)
    return _gate(
        job,
        lm,
        skill_metric,
        on_case,
        examples=skill_examples(job.rows, registry, settings),
        strata=("needs_skill", "expected_skill"),
        program=skills.build_skill_selector(available, job.state, decision_model=lm.model),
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


def memory_examples(rows: Rows) -> list[dspy.Example]:
    """Read memory rows, with the existing memories prepared as chat prepares them."""
    examples = []
    for index, raw in enumerate(rows, 1):
        row = datasets.checked(datasets.MemoryRow.model_validate, raw, location=f"Row:{index}")
        memories = [
            {
                "id": existing.id or f"mem-{number}",
                "content": memory.memory_fact(existing.content)[:1000],
                "scope": existing.scope or "session",
                "status": existing.status or ("approved" if existing.approved else "pending"),
            }
            for number, existing in enumerate(row.existing_memories[:3], 1)
        ]
        examples.append(
            dspy.Example(
                task=row.task[:2000],
                answer=row.answer.strip()[:4000],
                worth_saving=row.worth_saving,
                action=row.action or ("insert" if row.worth_saving else "skip"),
                scope=row.scope or "session",
                existing_memories=memories,
                lineage=row.lineage,
                split=row.split,
            ).with_inputs("task", "answer", "existing_memories")
        )
    return examples


def _memory_gate(job: Job, settings: Settings, on_case: Callable[[], object]) -> Work:
    lm = _lm(job, settings, "decision_model")
    return _gate(
        job,
        lm,
        memory_metric,
        on_case,
        examples=memory_examples(job.rows),
        strata=("worth_saving", "action", "scope"),
        program=memory.memory_gate(job.state, lm.model),
        parameters=lambda predictor: _numbers(predictor.fields),
        state=lambda predictor: memory.memory_calibration(predictor, lm.model).model_dump(
            mode="json"
        ),
        explain=_explain_memory,
    )


def _explain_memory(example: dspy.Example, prediction: Any, _score: float) -> str:
    def describe(answer: Any) -> str:
        action = decision_value(answer.action)
        if not decision_value(answer.worth_saving) or action == "skip":
            return "skip"
        return f"{action} ({decision_value(answer.scope)})"

    return f"Expected {describe(example)}. Chose {describe(prediction)}."
