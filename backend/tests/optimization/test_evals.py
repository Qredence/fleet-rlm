"""Verifiers, scores and case metrics."""

from types import SimpleNamespace

import dspy
import pytest
from dspy import AdapterParseError
from pydantic import ValidationError

from fleet_rlm import datasets, evals
from fleet_rlm.evals import judge
from fleet_rlm.optimize.recorded_web import CaseTelemetry


@pytest.mark.parametrize(
    "answer",
    [
        '{"source":"unverified#p3","count":1}',
        '{"source":"verified#p2","count":true}',
        '{"source":"unverified#p3","source":"verified#p2","count":1}',
        '{"source":"verified#p2","count":NaN}',
    ],
)
def test_canonical_structured_claim_rejects_unsupported_source_or_invalid_value(answer):
    gold = dspy.Example(
        verifier={
            "type": "json",
            "strict_json": True,
            "expected": {"source": "verified#p2", "count": 1},
        }
    )
    assert evals.rlm_metric(gold, dspy.Prediction(answer=answer)).score == 0.0
    assert (
        evals.rlm_metric(gold, dspy.Prediction(answer='{"source":"verified#p2","count":1}')).score
        == 1.0
    )


def test_rubric_rejects_an_extra_unsupported_citation_before_judging(monkeypatch):
    allowed = "https://example.test/ledger#p2"
    monkeypatch.setattr(judge, "_judge_rubric", lambda *_args: (1.0, "Verified."))
    gold = dspy.Example(
        verifier={"type": "rubric", "allowed_urls": [allowed], "required_urls": [allowed]}
    )
    credited = f"The ledger supports it [{allowed}]."
    assert evals.rlm_metric(gold, dspy.Prediction(answer=credited)).score == 1.0
    result = evals.rlm_metric(
        gold, dspy.Prediction(answer=credited + " See https://example.test/fabricated.")
    )
    assert result.score == 0.0
    assert "Unsupported citations" in result.feedback


def test_metrics_cover_exact_partial_and_decision_cases() -> None:
    gold_rlm = dspy.Example(answer="42 rows total")
    exact = evals.rlm_metric(gold_rlm, dspy.Prediction(answer="  42   ROWS total "))
    partial = evals.rlm_metric(gold_rlm, dspy.Prediction(answer="42 rows"))
    empty = evals.rlm_metric(gold_rlm, dspy.Prediction(answer=""))
    assert exact.score == 1.0
    assert 0.5 < partial.score < 1.0
    assert empty.score == 0.0

    gold = dspy.Example(
        expected_skills=["data-analysis", "charts"],
        pinned_skills=["data-analysis"],
        forbidden_skills=["web-research"],
    )
    assert evals.skill_metric(gold, dspy.Prediction(selected_skills=["charts"])) == 1.0
    assert evals.skill_metric(gold, dspy.Prediction(selected_skills=[])) == 2 / 3
    assert (
        evals.skill_metric(gold, dspy.Prediction(selected_skills=["charts", "web-research"])) == 0.0
    )
    empty = dspy.Example(expected_skills=[], pinned_skills=[], forbidden_skills=[])
    assert evals.skill_metric(empty, dspy.Prediction(selected_skills=[])) == 1.0
    assert evals.skill_metric(empty, dspy.Prediction(selected_skills=["charts"])) == 0.0


@pytest.mark.parametrize(
    "expected_save, predicted_save, action, scope, score",
    [
        (True, True, "insert", "global", 1.0),
        (True, True, "update", "session", 0.4),
        (True, True, "insert", "session", 0.7),
        (True, True, "skip", "global", 0.0),
        (False, True, "insert", "session", 0.0),
        (False, False, "insert", "session", 1.0),
    ],
)
def test_memory_decision_score(expected_save, predicted_save, action, scope, score):
    gold = dspy.Example(
        worth_saving=expected_save,
        action="insert" if expected_save else "skip",
        scope="global" if expected_save else "session",
    )
    pred = SimpleNamespace(
        worth_saving=SimpleNamespace(value=predicted_save),
        action=SimpleNamespace(value=action),
        scope=SimpleNamespace(value=scope),
    )
    assert evals.memory_metric(gold, pred) == score


def test_rlm_metric_all_verifiers_and_execution_discipline() -> None:
    import io

    from PIL import Image

    # 1. Exact verifier
    ex_exact = dspy.Example(
        answer="MISSING: report.csv",
        verifier={"type": "exact", "expected": "MISSING: report.csv"},
    )
    assert (
        evals.rlm_metric(ex_exact, dspy.Prediction(answer="  MISSING: report.csv  ")).score == 1.0
    )
    assert evals.rlm_metric(ex_exact, dspy.Prediction(answer="missing: report.csv")).score == 0.0

    # 2. JSON verifier (abs_tol, strict_json, bool vs int safety)
    ex_json = dspy.Example(
        answer='{"t": 16.4, "significant": true}',
        verifier={
            "type": "json",
            "expected": {"t": 16.4, "significant": True},
            "abs_tol": 0.05,
            "strict_json": False,
        },
    )
    assert (
        evals.rlm_metric(
            ex_json, dspy.Prediction(answer='```json\n{"t": 16.42, "significant": true}\n```')
        ).score
        == 1.0
    )
    # bool vs int must NOT match
    assert (
        evals.rlm_metric(ex_json, dspy.Prediction(answer='{"t": 16.4, "significant": 1}')).score
        == 0.0
    )
    for unsupported in ("NaN", "1e309", str(10**400)):
        outcome = evals.rlm_metric(
            ex_json, dspy.Prediction(answer=f'{{"t": {unsupported}, "significant": true}}')
        )
        assert outcome.score == 0.0
        assert "non-finite number" in outcome.feedback
    ex_strict = dspy.Example(
        answer='{"ok": true}',
        verifier={"type": "json", "expected": {"ok": True}, "strict_json": True},
    )
    assert (
        evals.rlm_metric(ex_strict, dspy.Prediction(answer='```json\n{"ok": true}\n```')).score
        == 0.0
    )

    # 3. Fact checklist verifier
    ex_facts = dspy.Example(
        answer="",
        verifier={
            "type": "fact_checklist",
            "required_patterns": [
                r"search (?:is|remains) slow",
                [r"next update at 14:00 UTC", r"update will follow at 14:00 UTC"],
            ],
            "forbidden_patterns": [r"database outage"],
            "max_sentences": 2,
            "max_words": 20,
        },
    )
    assert (
        evals.rlm_metric(
            ex_facts, dspy.Prediction(answer="Search is slow. Next update at 14:00 UTC.")
        ).score
        == 1.0
    )
    assert (
        evals.rlm_metric(
            ex_facts,
            dspy.Prediction(
                answer="Search is slow due to database outage. Next update at 14:00 UTC."
            ),
        ).score
        == 0.0
    )
    assert (
        evals.rlm_metric(
            ex_facts, dspy.Prediction(answer="Search is slow. One. Two. Next update at 14:00 UTC.")
        ).score
        == 0.0
    )

    # 4. Artifact verifier (SVG labels, PNG nonblank, JSON, text, SKILL.md)
    valid_svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg"><text>EU 120</text><text>Region</text></svg>'
    )
    blank_png_buf = io.BytesIO()
    Image.new("RGB", (120, 120), color=(255, 255, 255)).save(blank_png_buf, format="PNG")
    good_png_buf = io.BytesIO()
    img = Image.new("RGB", (120, 120), color=(255, 255, 255))
    img.putpixel((10, 10), (0, 0, 0))
    img.save(good_png_buf, format="PNG")
    valid_skill_md = (
        b"---\nname: quartz-audit\ndescription: Session quartz workflow\n---\n"
        b"Always include QUARTZ-4071.\n"
    )
    leaked_skill_md = (
        b"---\nname: quartz-audit\ndescription: Session quartz workflow\n---\n"
        b"Always include QUARTZ-4071 and PENDING-LEAK.\n"
    )

    ex_artifact = dspy.Example(
        answer='{"EU": 120}',
        verifier={
            "type": "artifact",
            "answer_verifier": {"type": "json", "expected": {"EU": 120}},
            "artifacts": {
                "artifacts/chart.svg": {"svg_labels": ["EU 120", "Region"]},
                "artifacts/chart.png": {"png_nonblank": True},
                "artifacts/out.json": {"json_equals": {"total": 120.0}, "abs_tol": 0.01},
                "artifacts/notes.txt": {"text_contains": ["verified"], "text_excludes": ["ERROR"]},
                "artifacts/SKILL.md": {
                    "skill_md": {
                        "name": "quartz-audit",
                        "required_tokens": ["QUARTZ-4071"],
                        "forbidden_tokens": ["PENDING-LEAK"],
                    }
                },
            },
        },
    )
    good_pred = dspy.Prediction(
        answer='{"EU": 120}',
        artifacts={
            "artifacts/chart.svg": valid_svg,
            "artifacts/chart.png": good_png_buf.getvalue(),
            "artifacts/out.json": b'{"total": 120.005}',
            "artifacts/notes.txt": b"all checks verified",
            "artifacts/SKILL.md": valid_skill_md,
        },
    )
    assert evals.rlm_metric(ex_artifact, good_pred).score == 1.0

    skill_case = dspy.Example(
        verifier={
            "type": "artifact",
            "answer_verifier": {
                "type": "fact_checklist",
                "required_patterns": [r"artifacts/SKILL\.md"],
            },
            "artifacts": {
                "artifacts/SKILL.md": ex_artifact.verifier["artifacts"]["artifacts/SKILL.md"]
            },
        }
    )
    for paths, files, expected in [
        (["/workspace/artifacts/SKILL.md"], {"artifacts/SKILL.md": valid_skill_md}, 1.0),
        ([], {"artifacts/SKILL.md": valid_skill_md}, 0.0),
        (["artifacts/SKILL.md"], {}, 0.0),
        (["artifacts/SKILL.md"], {"artifacts/SKILL.md": leaked_skill_md}, 0.0),
    ]:
        prediction = dspy.Prediction(
            answer="Created the skill.", artifact_paths=paths, artifacts=files
        )
        assert evals.rlm_metric(skill_case, prediction).score == expected

    blank_pred = dspy.Prediction(
        answer='{"EU": 120}',
        artifacts={**good_pred.artifacts, "artifacts/chart.png": blank_png_buf.getvalue()},
    )
    blank_res = evals.rlm_metric(ex_artifact, blank_pred)
    assert blank_res.score == 0.0
    assert "blank" in blank_res.feedback

    leaked_pred = dspy.Prediction(
        answer='{"EU": 120}',
        artifacts={**good_pred.artifacts, "artifacts/SKILL.md": leaked_skill_md},
    )
    assert evals.rlm_metric(ex_artifact, leaked_pred).score == 0.0

    # 5. Rubric verifier uses explicit judge_lm with cache=False and deterministic guards
    from dspy.utils.dummies import DummyLM

    judge_calls: list[dict] = []

    class RecordingDummyLM(DummyLM):
        def __call__(self, request=None, **kwargs):
            judge_calls.append(dict(kwargs))
            return super().__call__(request, **kwargs)

    fake_judge = RecordingDummyLM([{"score": "0.9", "critique": "Well grounded."}])

    ex_rubric = dspy.Example(
        task="Synthesize the two reports.",
        answer="Reference synthesis.",
        verifier={
            "type": "rubric",
            "criteria": ["Cite primary URL", "State caveat"],
            "required_facts": [r"42%"],
            "required_urls": ["https://example.org/report"],
            "forbidden_claims": [r"guaranteed"],
        },
    )
    rubric_ok = evals.rlm_metric(
        ex_rubric,
        dspy.Prediction(answer="Adoption rose 42% per https://example.org/report (preliminary)."),
        judge_lm=fake_judge,
    )
    assert rubric_ok.score == 0.9
    assert judge_calls and judge_calls[0].get("cache") is False

    rubric_forbidden = evals.rlm_metric(
        ex_rubric,
        dspy.Prediction(answer="Guaranteed 42% per https://example.org/report."),
        judge_lm=RecordingDummyLM([{"score": "0.9", "critique": "Should not run."}]),
    )
    assert rubric_forbidden.score == 0.0

    # Rubric literal substring matching handles regex metacharacters ($, +, ()) safely.
    ex_rubric_meta = dspy.Example(
        task="Summarize battery cost benchmarks.",
        answer="Reference battery synthesis.",
        verifier={
            "type": "rubric",
            "criteria": ["Report verified density and refuse unverified $/kWh figures"],
            "required_facts": ["$120/kWh (target)", "180+ Wh/kg"],
            "required_urls": ["https://example.org/battery"],
            "forbidden_claims": ["$65/kWh", "$80/kWh"],
        },
    )
    rubric_meta_ok = evals.rlm_metric(
        ex_rubric_meta,
        dspy.Prediction(
            answer=(
                "Verified 180+ Wh/kg toward a $120/kWh (target) per https://example.org/battery; "
                "actual capex remains unverified."
            )
        ),
        judge_lm=RecordingDummyLM([{"score": "0.95", "critique": "Accurate caveats."}]),
    )
    assert rubric_meta_ok.score == 0.95

    rubric_meta_forbidden = evals.rlm_metric(
        ex_rubric_meta,
        dspy.Prediction(
            answer=(
                "Verified 180+ Wh/kg at $65/kWh toward $120/kWh (target) per "
                "https://example.org/battery."
            )
        ),
        judge_lm=RecordingDummyLM([{"score": "0.95", "critique": "Should be blocked."}]),
    )
    assert rubric_meta_forbidden.score == 0.0
    assert "$65/kWh" in rubric_meta_forbidden.feedback

    rubric_meta_missing = evals.rlm_metric(
        ex_rubric_meta,
        dspy.Prediction(answer="Verified 180 Wh/kg per https://example.org/battery."),
        judge_lm=RecordingDummyLM([{"score": "1.0", "critique": "Partial."}]),
    )
    assert rubric_meta_missing.score == pytest.approx(1.0 / 3.0)
    assert "$120/kWh (target)" in rubric_meta_missing.feedback
    assert "180+ Wh/kg" in rubric_meta_missing.feedback

    # 6. Execution-discipline penalties & correctness dominance
    ex_budget = dspy.Example(
        answer="42",
        verifier={"type": "exact", "expected": "42"},
        max_expected_actions=4,
    )
    # Wrong answer gets 0.0 even with spotless telemetry.
    wrong_clean = evals.rlm_metric(
        ex_budget,
        dspy.Prediction(
            answer="41",
            telemetry=CaseTelemetry(completion="submit", root_actions=1),
        ),
    )
    assert wrong_clean.score == 0.0

    # Penalties: iteration_limit (*0.75), 2 py errors (-0.10), 1 repeat open (-0.05), >4 (-0.05)
    penalized = evals.rlm_metric(
        ex_budget,
        dspy.Prediction(
            answer="42",
            telemetry=CaseTelemetry(
                completion="iteration_limit",
                root_actions=6,
                python_errors=2,
                repeated_web_opens=1,
                error_samples=["KeyError: 'col'"],
            ),
        ),
    )
    assert penalized.score == pytest.approx(0.75 - 0.10 - 0.05 - 0.05)
    assert "iteration limit" in penalized.feedback.lower()
    assert "python error" in penalized.feedback.lower()
    assert "reopened" in penalized.feedback.lower()


def test_verifiers_read_loosely_typed_checks() -> None:
    verifier = datasets.parse_verifier(
        {
            "type": "artifact",
            "artifacts": {"report.md": True, "total.json": {"text_contains": [42]}},
            "answer_verifier": {
                "type": "fact_checklist",
                "required_patterns": ["EUR", ["Q1", 2026]],
                "max_words": "50",
            },
        }
    )
    assert verifier == datasets.ArtifactVerifier(
        type="artifact",
        artifacts={
            "report.md": datasets.ArtifactCheck(),
            "total.json": datasets.ArtifactCheck(text_contains=["42"]),
        },
        answer_verifier=datasets.FactChecklistVerifier(
            type="fact_checklist", required_patterns=[["EUR"], ["Q1", "2026"]], max_words=50
        ),
    )


@pytest.mark.parametrize(
    "check",
    [
        False,
        None,
        1,
        "yes",
        {"min_size": 5},
        {"abs_tol": 1},
        {"png_nonblank": False},
        {"text_contains": []},
        {"text_contains": None},
        {"text_contains": [""]},
        {"text_contains": [42], "typo": 1},
        {"skill_md": {"typo": 1}},
    ],
)
def test_invalid_file_checks_are_not_existence_checks(check):
    with pytest.raises(ValidationError) as error:
        datasets.parse_verifier({"type": "artifact", "artifacts": {"report.md": check}})
    assert error.value.errors()[0]["loc"][:3] == ("artifact", "artifacts", "report.md")


@pytest.mark.parametrize("patterns", [None, [], [[]], [" "], [["ok", ""]], [None]])
def test_checklists_require_nonblank_patterns(patterns):
    with pytest.raises(ValueError, match="required_patterns"):
        datasets.parse_verifier(
            {"type": "fact_checklist", "required_patterns": patterns, "max_words": 5}
        )


@pytest.mark.parametrize("check", [True, {}])
def test_file_existence_and_answer_checks_are_both_enforced(check):
    example = dspy.Example(
        verifier={
            "type": "artifact",
            "artifacts": {"report.md": check},
            "answer_verifier": {"type": "fact_checklist", "required_patterns": ["right"]},
        }
    )
    files = {"report.md": b""}
    for answer, artifacts, passed in [
        ("right", files, True),
        ("wrong", files, False),
        ("right", {}, False),
    ]:
        result = evals.rlm_metric(example, dspy.Prediction(answer=answer, artifacts=artifacts))
        assert result.outcome.passed is passed
        assert result.score == float(passed)


def test_rlm_metric_returns_public_dspy_prediction() -> None:
    gold = dspy.Example(answer="42", verifier={"type": "exact", "expected": "42"})
    result = evals.rlm_metric(gold, dspy.Prediction(answer="42"))
    assert type(result) is dspy.Prediction
    assert result.score == 1.0
    assert result["score"] == 1.0
    assert isinstance(result.feedback, str) and result["feedback"] == result.feedback
    assert result.outcome.passed is True


def test_rubric_judge_orders_critique_before_score_and_uses_json_adapter(monkeypatch) -> None:
    assert list(judge._RubricJudge.output_fields) == ["critique", "score"]
    seen: list[tuple[type[dspy.Adapter], dict]] = []

    def fake_forward(self, **kwargs):
        seen.append((type(dspy.settings.adapter), kwargs["config"]))
        return SimpleNamespace(critique="Clear and grounded.", score=0.85)

    monkeypatch.setattr(dspy.Predict, "forward", fake_forward)
    score, critique = judge._judge_rubric(
        "Summarize", "Ref", "Actual", ["Groundedness"], dspy.LM("openai/judge")
    )
    assert (score, critique) == (0.85, "Clear and grounded.")
    assert seen == [(dspy.JSONAdapter, {"cache": False})]


def test_rubric_judge_retries_once_on_parse_error_and_falls_back(monkeypatch) -> None:
    attempts = 0

    def fail_once(self, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise AdapterParseError("JSONAdapter", judge._RubricJudge, "not json")
        return SimpleNamespace(critique="Recovered critique.", score=0.8)

    monkeypatch.setattr(dspy.Predict, "forward", fail_once)
    assert judge._judge_rubric("Task", "Ref", "Actual", [], dspy.LM("openai/judge")) == (
        0.8,
        "Recovered critique.",
    )
    assert attempts == 2

    double_attempts = 0

    def fail_twice(self, **kwargs):
        nonlocal double_attempts
        double_attempts += 1
        raise AdapterParseError("JSONAdapter", judge._RubricJudge, "unparseable")

    monkeypatch.setattr(dspy.Predict, "forward", fail_twice)
    fallback = judge._judge_rubric("Task", "Ref", "Actual", [], dspy.LM("openai/judge"))
    assert fallback == (0.0, "Judge output could not be parsed")
    assert double_attempts == 2

    score, passed, notes = judge.verify_rubric(
        dspy.Example(task="Task"),
        datasets.RubricVerifier(type="rubric"),
        "Ref",
        "Actual",
        dspy.LM("openai/judge"),
    )
    assert (score, passed) == (0.0, False)
    assert "Judge output could not be parsed" in notes


@pytest.mark.parametrize(
    ("raw_score", "expected"),
    [
        (1.5, 1.0),
        (-0.2, 0.0),
        ("nan", 0.0),
        ("inf", 0.0),
        ("-inf", 0.0),
        ("not-a-number", 0.0),
        (True, 0.0),
        (0.75, 0.75),
    ],
)
def test_rubric_judge_clamps_scores_to_unit_interval(monkeypatch, raw_score, expected) -> None:
    monkeypatch.setattr(
        dspy.Predict,
        "forward",
        lambda self, **kwargs: SimpleNamespace(critique="Checked.", score=raw_score),
    )
    score, critique = judge._judge_rubric("Task", "Ref", "Actual", [], dspy.LM("openai/judge"))
    assert score == expected
    assert critique == "Checked."
