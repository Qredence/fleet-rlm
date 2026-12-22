"""The bundled evaluation of a memory procedure."""

from types import SimpleNamespace

import dspy
import pytest

from fleet_rlm import opt_runner, optimize, skills


@pytest.fixture
def memory_recipe():
    from runpy import run_path

    return SimpleNamespace(**run_path(str(opt_runner.memory_workflow() / "evaluate.py")))


def test_memory_recipe_replays_truncation_with_serving_accounting(memory_recipe):
    cases = memory_recipe.load_cases()
    assert len(cases) == 24 and sum(c.split == "holdout" for c in cases.values()) == 10
    bundled = skills.SkillRegistry.load(skills.bundled_skills_dir()).pin_names()
    assert "evaluate-memory" not in bundled
    case = cases["kite"]
    web = memory_recipe.ReplayWeb(case, skills.load_host_module(bundled["web-research"]))
    first, cached, suppressed = [web.web.web_open(case.broad) for _ in range(3)]
    assert first["truncated"] and cached["reused"]
    assert suppressed["error_code"] == "repeat_open_suppressed"
    assert [row["budget"]["used"] for row in (first, cached, suppressed)] == [1, 1, 1]
    assert not web.opened
    web.web.web_open(case.source)
    assert web.opened == {case.source}


def test_memory_recipe_distinguishes_useful_and_harmful_procedures(memory_recipe):
    from collections import Counter

    cases = memory_recipe.load_cases()
    holdout = [c for c in cases.values() if c.split == "holdout"]
    recalls = {c.id: {"supplied": c.applicable, "preserved": True} for c in holdout}
    rows = []
    for case in holdout:
        answer = f"{case.value}\n{case.source}" if case.uses_web else case.value
        for repeat in range(1, 4):
            for arm in ("baseline", "current", "proposal"):
                used = (2 if arm == "proposal" else 3) if case.applicable else int(case.uses_web)
                text = "unsupported" if case.applicable and arm == "current" else answer
                rows.append(
                    {
                        "arm": arm,
                        "repeat": repeat,
                        **memory_recipe.score_case(
                            case, text, {case.source}, True, Counter(), used
                        ),
                    }
                )
    current = memory_recipe.compare(rows, "current", recalls)
    proposal = memory_recipe.compare(rows, "proposal", recalls)
    assert current["verdict"] == "Worse" and not current["qualified"]
    assert proposal["verdict"] == "Improved" and proposal["qualified"]
    recalls["thimble"]["supplied"] = True
    assert not memory_recipe.compare(rows, "proposal", recalls)["qualified"]
    assert memory_recipe.compare(rows[:-1], "proposal", recalls)["verdict"] == "Inconclusive"


def test_memory_recipe_native_gepa_keeps_holdout_out_of_search(memory_recipe):
    from collections import Counter

    from dspy.utils import DummyLM

    cases = memory_recipe.load_cases()
    observed = []

    def run(case_id, procedure):
        case = cases[case_id]
        observed.append(case.split)
        improved = procedure == "Narrow the extraction search."
        answer = f"{case.value}\n{case.source}" if improved else "wrong"
        return memory_recipe.score_case(case, answer, {case.source}, True, Counter(), 2)

    search = memory_recipe.CounterLimit(
        48, "optimizing", optimize.common.ProgressEmitter(None), run
    )
    lm = DummyLM([{"new_instruction": "Narrow the extraction search."}] * 20)
    selected = memory_recipe.propose(cases, "Keep trying the broad URL.", lm, search)
    assert selected == "Narrow the extraction search."
    assert set(observed) == {"train", "validation"}
    assert search.count == len(observed) <= 48
    observed.clear()
    paired = memory_recipe.CounterLimit(
        90, "evaluating", optimize.common.ProgressEmitter(None), run
    )
    timeouts: list[float] = []
    real_evaluate = dspy.Evaluate

    class RecordingEvaluate(real_evaluate):
        def __init__(self, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            super().__init__(**kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(dspy, "Evaluate", RecordingEvaluate)
        rows = memory_recipe.holdout(
            cases, {"baseline": "", "current": "bad", "proposal": selected}, paired
        )
    assert timeouts == [0]
    assert len(rows) == 90 and set(observed) == {"holdout"}
