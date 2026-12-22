"""Run the optimizer in this process on small datasets."""

import json
from pathlib import Path
from types import SimpleNamespace

import dspy
from dspy.clients.base_lm import BaseLM
from dspy.evaluate.evaluate import EvaluationResult
from dspy.teleprompt.gepa.gepa_utils import ScoreWithFeedback

from fleet_rlm import evals, optimize, skills
from fleet_rlm.config import Settings
from fleet_rlm.opt_spec import WorkerSpec

BRANCH_URL = (
    "postgresql+psycopg://user:password@ep-branch-123-pooler.region.aws.neon.tech/fleet"
    "?sslmode=require"
)


def write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    return path


def worker_run(target: str, settings: Settings, **options) -> optimize.common.WorkerRun:
    """Prepare a run from the same validated inputs as the command line."""
    spec = WorkerSpec.model_validate({"target": target, "database_url": BRANCH_URL} | options)
    progress = optimize.common.ProgressEmitter(spec.progress_file)
    return optimize.common.prepare_run(spec, settings, progress)


def run_optimizer(target: str, settings: Settings, **options) -> optimize.common.OptimizationResult:
    run = worker_run(target, settings, **options)
    if target == "rlm":
        return optimize.rlm_search.optimize_rlm(run)
    return optimize.reanchor.optimize_reanchor(run)


def revised_candidate(student, instruction):
    compiled = student.deepcopy()
    signature = compiled.generate_action.signature
    assert signature is not None
    compiled.generate_action.signature = signature.with_instructions(
        f"{signature.instructions or ''}\n{instruction}"
    )
    return compiled


def exact_holdout(case_id, lineage, task, answer, *, blocking=False):
    return {
        "id": case_id,
        "lineage": lineage,
        "split": "holdout",
        "task": task,
        "answer": answer,
        "blocking": blocking,
        "verifier": {"type": "exact", "expected": answer},
    }


def holdout_at_score(devset, score: float) -> EvaluationResult:
    outcome = evals.RlmCaseOutcome(score / 100, 1.0, True, "Checked", False, {})
    return EvaluationResult(
        score,
        [
            (
                ex,
                dspy.Prediction(answer=ex.answer),
                ScoreWithFeedback(score=outcome.score, feedback=outcome.feedback, outcome=outcome),
            )
            for ex in devset
        ],
    )


def tuned(student: dspy.Module) -> dspy.Module:
    """Stand in for GEPA: the same program with one more instruction."""
    candidate = student.deepcopy()
    action = candidate.rlm.generate_action
    action.signature = action.signature.append_instructions("Check row counts before submitting.")
    return candidate


class FakeSkillLM(BaseLM):
    supports_decision_requests = True

    def __init__(self, registry, route):
        super().__init__(model="typesafe:jev-1.14.0", cache=True)
        self.names = {skills.route._field_name(skill): skill.name for skill in registry.skills}
        self.route = route

    def __call__(self, request, **kwargs):
        task = json.loads(request.messages[0].parts[0].value["inputs"]["task"])
        answers = {
            field: {"noul": self.route(task, self.names[field])}
            for field in request.config.extensions["questions"]
        }
        return SimpleNamespace(provider_data={"typesafe": {"answers": answers}})


class FakeMemoryLM(BaseLM):
    """Answer the memory gate with a scripted probability that a turn is worth saving."""

    supports_decision_requests = True

    def __init__(self, *, remember: float = 0.9, other: float = 0.1):
        super().__init__(model="typesafe:jev-latest", cache=True)
        self.remember, self.other = remember, other

    def __call__(self, request, **kwargs):
        task = request.messages[0].parts[0].value["inputs"]["task"]
        answers = {
            "worth_saving": {"noul": self.remember if "Remember" in task else self.other},
            "action": {
                "probabilities": {"insert": 0.85, "update": 0.10, "skip": 0.05},
                "confidence": 0.85,
            },
            "scope": {"probabilities": {"global": 0.80, "session": 0.20}, "confidence": 0.80},
        }
        return SimpleNamespace(provider_data={"typesafe": {"answers": answers}})
