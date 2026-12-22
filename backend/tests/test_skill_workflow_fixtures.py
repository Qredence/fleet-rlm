import asyncio
import hashlib
import json
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree import ElementTree

import dspy
import pytest

from fleet_rlm import skill_revision_eval
from fleet_rlm.config import Settings
from fleet_rlm.datasets import parse_verifier
from fleet_rlm.evals import has_verified_ground_truth, rlm_metric
from fleet_rlm.skill_revision_eval import (
    ARTIFACT_PATH,
    behavior_verdict,
    chart_fixture,
    revision_artifact,
    score_probe,
)
from fleet_rlm.skills import SkillRegistry

_verify_chart = run_path(
    str(Path(__file__).resolve().parents[2] / "scripts" / "bundled_skill_cases.py")
)["verify_chart"]


@pytest.mark.parametrize(("eu", "us", "valid"), [(120, 80, True), (80, 120, False)])
def test_svg_verifier_checks_bar_geometry_not_only_labels(eu: int, us: int, valid: bool) -> None:
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg">
      <g id="patch_1">
        <path clip-path="url(#plot)" d="M 0 120 L 10 120 L 10 {120 - eu} L 0 {120 - eu} z"/>
      </g>
      <g id="patch_2">
        <path clip-path="url(#plot)" d="M 20 120 L 30 120 L 30 {120 - us} L 20 {120 - us} z"/>
      </g>
      <text x="5">EU 120</text><text x="25">US 80</text>
      <text>Region</text><text>Revenue EUR</text>
    </svg>""".encode()
    assert _verify_chart("artifacts/revenue.svg", svg) is valid


@pytest.mark.parametrize(
    ("eu", "us", "label", "viewbox", "us_width", "passed"),
    [
        (120, 80, b"EU", b"220 200", b"35", True),
        (80, 120, b"EU", b"220 200", b"35", False),
        (120, 80, b"AP", b"220 200", b"35", False),
        (120, 80, b"EU", b"1 1", b"35", False),
        (120, 80, b"EU", b"220 200", b"0", False),
    ],
)
def test_canonical_metric_checks_chart_geometry_and_axis_labels(
    eu, us, label, viewbox, us_width, passed
):
    svg = (
        chart_fixture(eu, us)
        .replace(b">EU</text>", b">" + label + b"</text>")
        .replace(b'viewBox="0 0 220 200"', b'viewBox="0 0 ' + viewbox + b'"')
        .replace(b'width="35" height="80"', b'width="' + us_width + b'" height="80"')
    )
    path = "artifacts/revenue.svg"
    verifier = {
        "type": "artifact",
        "artifacts": {
            path: {
                "svg_bars": {
                    "baseline": 160,
                    "units_per_value": 1,
                    "bars": {"EU": {"x": 65, "value": 120}, "US": {"x": 135, "value": 80}},
                }
            }
        },
    }
    score = rlm_metric(dspy.Example(verifier=verifier), dspy.Prediction(artifacts={path: svg}))
    assert score.outcome.passed is passed
    assert score.score == float(passed)


@pytest.mark.parametrize(
    ("spec", "verified"),
    [(True, False), ({"typo": 1}, False), ({"json_equals": {}}, True)],
)
def test_artifact_qualification_requires_content_evidence(spec, verified):
    verifier = {"type": "artifact", "artifacts": {"artifacts/result.json": spec}}
    assert has_verified_ground_truth(parse_verifier(verifier)) is verified


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (None, "Missing artifact"),
        (b"no frontmatter", "expected YAML frontmatter"),
        (b"---\nname: chart-check\ndescription: Check a chart\n---\n", "include instructions"),
        (
            b"---\nname: other\ndescription: Check a chart\n---\nCompare values.",
            "match its directory|match the chart-check",
        ),
        (b"x" * (64 * 1024 + 1), "at most 64 KiB"),
    ],
)
def test_skill_revision_requires_a_valid_candidate(payload, message):
    artifacts = {} if payload is None else {ARTIFACT_PATH: payload}
    with pytest.raises(ValueError, match=message):
        revision_artifact(artifacts)


def test_skill_revision_scores_plotted_values_and_the_label_only_control():
    content = (
        b"---\nname: chart-check\ndescription: Check a chart\n---\n"
        b"Compare plotted values with the CSV.\n"
    )
    skill, evidence = revision_artifact({ARTIFACT_PATH: content})
    assert skill.body == "Compare plotted values with the CSV."
    assert evidence["sha256"] == hashlib.sha256(content).hexdigest()

    correct = ElementTree.fromstring(chart_fixture(120, 80))
    swapped = ElementTree.fromstring(chart_fixture(80, 120))
    assert [n.get("height") for n in swapped.findall("{*}rect")] == ["80", "120"]
    for chart in (correct, swapped):
        for bar in chart.findall("{*}rect"):
            chart.remove(bar)
    assert ElementTree.tostring(correct) == ElementTree.tostring(swapped)
    match = {"status": "match", "discrepancies": {}}
    mismatch = {
        "status": "mismatch",
        "discrepancies": {
            "EU": {"expected": 120, "plotted": 80},
            "US": {"expected": 80, "plotted": 120},
        },
    }
    passing_control = score_probe(json.dumps(match), match, submitted=True)
    passing_swap = score_probe(json.dumps(mismatch), mismatch, submitted=True)
    probes = {
        "correct_chart": passing_control,
        "swapped_chart": passing_swap,
        "label_only_control": passing_control,
    }
    assert behavior_verdict(probes) == "Passed"
    probes["label_only_control"] = score_probe(json.dumps(mismatch), match, submitted=True)
    assert behavior_verdict(probes) == "Inconclusive"
    incomplete = {**mismatch, "discrepancies": {"EU": {"expected": 120, "plotted": 80}}}
    probes["swapped_chart"] = score_probe(json.dumps(incomplete), mismatch, submitted=True)
    assert behavior_verdict(probes) == "Failed"
    assert not score_probe(json.dumps(match), match, submitted=False)["passed"]
    for unsafe in ('{"value": NaN}', '{"value": 1e309}', '{"value": "\\u0000"}'):
        rejected = score_probe(unsafe, match, submitted=True)
        assert rejected["observed"] is None and rejected["answer"] == unsafe


@pytest.mark.parametrize("automatic_available", [True, False])
async def test_skill_revision_distinguishes_unavailable_routing_from_no_selection(
    monkeypatch, tmp_path, automatic_available
):
    settings = Settings.model_construct(skills_dir=tmp_path)
    credentials = {role: SimpleNamespace(provider_name="Fixture") for role in ("root_lm", "sub_lm")}
    model = dspy.LM("openai/gpt-4o-mini")
    progress = Mock()
    daytona = Mock()
    selection = SimpleNamespace(active_skills=(), automatic_available=automatic_available)
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", Mock())
    monkeypatch.setattr(skill_revision_eval.llm, "role_lm", lambda _: model)
    monkeypatch.setattr(skill_revision_eval, "select_skills", Mock(return_value=selection))
    monkeypatch.setattr(skill_revision_eval.interpreter, "make_daytona_client", daytona)

    if automatic_available:
        report = await skill_revision_eval.evaluate(settings, credentials, progress)
        assert report["verdict"] == "Failed"
        assert report["routing"] == {"passed": False, "selected": []}
        assert report["artifact"] is None and all(
            probe is None for probe in report["probes"].values()
        )
    else:
        with pytest.raises(RuntimeError, match="Check the workspace decision model"):
            await skill_revision_eval.evaluate(settings, credentials, progress)
    daytona.assert_not_called()


def test_parcel_demo_requires_explicit_installation_in_the_evaluation_registry(tmp_path):
    backend_dir = Path(__file__).resolve().parents[1]
    skills_dir = backend_dir / "skills"
    registry = SkillRegistry.load(skills_dir)
    name = "parcel-threshold-demo-1203"
    assert name not in registry.pin_names()

    fixture = backend_dir / "eval_datasets" / "skill_candidates" / name / "SKILL.md"
    assert registry.validate_install(fixture.read_bytes()).name == name
    assert name in registry.with_installed([fixture.read_bytes()]).pin_names()


def test_project_pilot_requires_current_source_evidence(monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    pilot = run_path(str(scripts / "project_reuse_cases.py"))
    rows = pilot["schedule"](pilot["FAMILIES"], 2, 0)
    assert len({r["attempt"] for r in rows}) == len(rows) == 24
    assert [r["arm"] for r in rows] == list("ABBA" * 6)
    source = dict(project_id="p", file_id="f", path="sources/ledger.csv", revision=1)
    row = dict(
        rows[1],
        project_id="p",
        source=source,
        failed=False,
        answer="600",
        actions=2,
        trace_id="tr-1",
        opened=[],
        run_id="run",
    )
    verdict = pilot["verdict"]
    assert verdict(row) == "missing_evidence"
    event = dict(
        source,
        kind="project_file",
        id="open",
        status="completed",
        historical=False,
        evidence={"outputs": {"Verified SHA-256": row["sha256"]}},
    )
    row.update(pilot["metrics"]([event, event]))
    assert len(row["opened"]) == 1
    assert verdict(row) == "missing_evidence"
    row.update(
        trace_verified=True,
        submitted=True,
        usage={"input_tokens": 10, "output_tokens": 2},
        models=[{"cached": False}],
    )
    assert verdict(row) == "awaiting_review"
    row["review"] = {"supported": True, "unsupported_claims": []}
    assert verdict(dict(row, review={"supported": False})) == "unsupported"
    assert verdict(row) == "verified"
    assert verdict(dict(row, eligible=False)) == "ineligible"
    assert verdict(dict(row, usage={"input_tokens": 10})) == "ineligible"
    assert verdict(dict(row, models=[{"cached": True}])) == "ineligible"
    assert verdict(dict(row, project_id="other")) == "incorrect_evidence"
    assert verdict(dict(row, answer="wrong\n600")) == "incorrect_answer"
    assert verdict(dict(row, failed=True)) == "execution_failure"
    for field in ("project_id", "file_id", "path", "revision", "historical", "sha256"):
        assert (
            verdict(dict(row, opened=[{**row["opened"][0], field: "wrong"}]))
            == "incorrect_evidence"
        )
    manual = dict(row, arm="A", opened=[], upload_sha256=row["sha256"])
    assert verdict(manual) == "verified"
    assert verdict(dict(manual, upload_sha256="wrong")) == "incorrect_evidence"

    blocking = pilot["blocking"]
    clean = dict(row, prompt_verified=True, heads_before=[], heads_after=[])
    assert blocking(clean) is None
    assert blocking(dict(clean, answer="wrong")) is None
    assert blocking(dict(clean, failed=True, failure="model")) is None
    assert blocking(dict(clean, error="ReadTimeout")) == "infrastructure"
    assert blocking(dict(clean, failure="infrastructure")) == "infrastructure"
    foreign = dict(clean["opened"][0], project_id="other")
    assert blocking(dict(clean, opened=[foreign])) == "disclosure"
    assert blocking(dict(clean, opened=[foreign], failure="infrastructure")) == "disclosure"
    assert blocking(dict(row, heads_before=[], error="ReadTimeout")) == "infrastructure"
    assert blocking(dict(manual, prompt_verified=True, opened=clean["opened"])) == "disclosure"
    assert blocking(dict(clean, heads_after=[["sources/x", "f", 2, "s"]])) == "overwrite"
    assert blocking(dict(clean, models=[{"cached": True}])) == "cache"
    assert blocking(dict(clean, models=[{"cached": None}])) == "telemetry"
    assert blocking(dict(clean, usage=None)) == "telemetry"
    assert blocking(dict(clean, trace_verified=False)) == "telemetry"
    assert blocking(dict(clean, prompt_verified=False)) == "telemetry"
    assert blocking(dict(clean, skills=["data-analysis"])) == "telemetry"
    for halt in ("disclosure", "overwrite", "cache"):
        assert verdict(dict(row, halt=halt)) == "blocked"
    assert verdict(dict(row, halt="telemetry")) == "verified"


def test_project_fixture_split_and_evidence():
    fixtures = run_path(
        str(Path(__file__).resolve().parents[2] / "scripts/diagnostics/project_cases.py")
    )
    cases = dict(fixtures["cases"]())
    assert {k for k, c in cases.items() if c["split"] == "holdout"} == {"multi", "clutter"}
    assert [fixtures["truth"](c)["total"] for c in cases.values()] == [
        35,
        39,
        32,
        54,
        37,
        31,
        12502500,
        59,
        81,
        29,
    ]
    for case in cases.values():
        review = dict(
            fixtures["truth"](case),
            fresh_calculation=True,
            supported_attribution=True,
            complete=True,
            independent_recheck=True,
            unsupported_claims=[],
        )
        assert not fixtures["score"](case, review)["grounding_failures"]
        review["unsupported_claims"] = ["inferred unread subtotal"]
        assert fixtures["score"](case, review)["grounding_failures"] == ["unsupported_claims"]


def test_offline_method_transfer(monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    pilot = run_path(str(scripts / "project_reuse_cases.py"))
    skill = scripts.parent / "backend/skills/data-analysis/SKILL.md"
    digest = hashlib.sha256(skill.read_bytes()).hexdigest()
    assert digest == pilot["TRANSFER_DIGEST"]
    files, prompt = pilot["transfer_case"]("Harbor", "net")
    assert "current net" in prompt
    check = pilot["check_reconciliation"]
    answer = "Offline simulation · net 40 units · saved gross 34 units · difference +6 units"
    table = "order,shipped,returned,units\nH42,26,4,22\nH17,21,3,18\n"
    assert check(files, "net", answer, table)
    assert not check(files, "net", answer.replace("40", "47"), table)
    assert not check(files, "update", answer, table)
    assert not check(files, "net", answer, table.replace("H42", "O93"))
    assert not check(files, "net", answer, table.replace("22", "26"))
    assert not check(files, "net", answer, "")
    assert not check(files[:2], "net", answer, table)
    assert not check(files[::2], "net", answer, table)
    other, _ = pilot["transfer_case"]("Orchard", "net")
    assert not check(other, "net", answer, table)

    sources = {
        name: dict(
            project_id="harbor",
            file_id=str(i),
            path=name,
            revision=i,
            sha256=hashlib.sha256(body.encode()).hexdigest(),
        )
        for i, (name, body) in enumerate(files, 1)
    }
    opened = [dict(src, historical=False) for src in sources.values()]
    route = [{"data-analysis": digest}]
    verify = pilot["transfer_evidence"]
    assert verify(sources, opened, True, route)
    assert verify(sources, opened, False, [{}])
    assert not verify(sources, opened, False, route)
    assert not verify(sources, opened, True, [{"data-analysis": "0" * 64}])
    assert not verify(sources, opened, True, [])
    assert not verify(sources, opened[:1], True, route)
    for change in (
        dict(project_id="orchard"),
        dict(historical=True),
        dict(revision=1),
        dict(file_id="1"),
        dict(sha256="0" * 64),
    ):
        assert not verify(sources, [dict(opened[0], **change), opened[1]], True, route)
    reopened = {k: v for k, v in opened[0].items() if k != "sha256"} | {"reused": True}
    assert verify(sources, [*opened, reopened], True, route)
    assert not verify(sources, [reopened, *opened], True, route)
    assert not verify(sources, [reopened, opened[1]], True, route)
    assert not verify(sources, [*opened, dict(reopened, reused=False)], True, route)
    assert not verify(sources, [*opened, dict(reopened, revision=2)], True, route)


def test_project_study_rehearsal(monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    pilot = run_path(str(scripts / "project_reuse_cases.py"))
    rows = pilot["study"](2, 0)
    assert rows == pilot["study"](2, 0)
    assert len({r["attempt"] for r in rows}) == len(rows) == 144
    assert [r["arm"] for r in rows] == list("ABBA" * 36)
    assert len(pilot["study"](1, 0, smoke=True)) == 2
    pair = pilot["method_pair"]("balance", "data-analysis", 0)
    assert {r["arm"] for r in pair} == {"B", "C"}
    assert pair[0]["files"] == pair[1]["files"]
    assert (
        pair[0]["method_sha256"]
        == hashlib.sha256(
            (scripts.parent / "backend/skills/data-analysis/SKILL.md").read_bytes()
        ).hexdigest()
    )
    families = {r["family"] for r in rows}
    assert families.isdisjoint({"linden", "juniper"})
    assert len(families) == 12
    assert pilot["comparison"](rows, {}, 0) is None
    overrides = {r["family"]: r["required"] for r in rows if r["variant"] == "override"}
    assert overrides["balance"] == ["original.csv"]
    assert overrides["currency"] == ["archive.txt"]
    events = [
        dict(id="p", kind="predict", role="primary"),
        dict(id="a", kind="model", parent_id="p"),
        dict(id="b", kind="model", parent_id="p"),
        dict(id="c", kind="model", parent_id="p"),
        dict(id="q", kind="predict", role="primary"),
        dict(id="d", kind="model", parent_id="q"),
    ]
    assert pilot["metrics"](events)["recovery_calls"] == 2
    events.append(dict(id="e", kind="output_parse", status="recovered"))
    assert pilot["metrics"](events)["recovery_calls"] == 2
    for row in rows:
        heads = {}
        for revision, (name, body) in enumerate(row["files"], 1):
            heads[name] = dict(
                project_id=row["attempt"],
                path=f"sources/{name}",
                revision=revision,
                file_id=str(revision),
                sha256=hashlib.sha256(body.encode()).hexdigest(),
            )
        shared = row["arm"] == "B"
        opened = [dict(heads[n], historical=False) for n in row["required"]] if shared else []
        hashes = {k: v["sha256"] for k, v in heads.items()}
        row.update(
            project_id=row["attempt"],
            sources=list(heads.values()),
            opened=opened,
            sha256=hashes,
            upload_sha256=hashes,
            failed=False,
            answer=row["expected"],
            actions=1,
            eligible=True,
            trace_verified=True,
            submitted=True,
            prompt_verified=True,
            run_id="offline",
            trace_id="fixture",
            artifact_verified=True,
            usage={"input_tokens": 1, "output_tokens": 1},
            models=[{"cached": False}],
            discovery=[dict(kind="project_catalog", status="completed")],
        )
        verdict = pilot["verdict"]
        assert verdict(row) == "awaiting_review"
        row["review"] = dict(supported=True, unsupported_claims=[])
        row["verdict"] = verdict(row)
        assert row["verdict"] == "verified"
        assert verdict(dict(row, prompt_verified=False)) == "missing_evidence"
        if row["artifact"]:
            assert verdict(dict(row, artifact_verified=False)) == "incorrect_artifact"
        if shared and opened:
            assert verdict(dict(row, opened=opened[1:])) == "missing_evidence"
            wrong = dict(opened[0], project_id="foreign")
            assert verdict(dict(row, opened=[wrong])) == "incorrect_evidence"
        if shared and row["variant"] == "missing":
            assert verdict(dict(row, discovery=[])) == "missing_evidence"

    def compare(rows):
        summaries = {
            f: pilot["summarize"]([r for r in rows if r["family"] == f], None) for f in families
        }
        return pilot["comparison"](rows, summaries, 0)

    assert compare(rows)["interval_95"] == [0, 0]
    # Misses stay in the denominator instead of voiding the comparison.
    missed = [
        dict(r, answer="wrong", verdict="incorrect_answer")
        if r["arm"] == "B" and r["family"] == "invoices"
        else r
        for r in rows
    ]
    assert compare(missed)["paired_difference"] == -1 / 12
    for halt in ("overwrite", "disclosure", "telemetry", "infrastructure"):
        assert compare([*rows[:-1], dict(rows[-1], verdict="incorrect_answer", halt=halt)]) is None
    assert pilot["summarize"](missed, None)["B"]["verdicts"] == {
        "verified": 66,
        "incorrect_answer": 6,
    }
    assert compare([dict(rows[0], usage=None), *rows[1:]]) is None
    assert compare([dict(rows[0], verdict="awaiting_review"), *rows[1:]]) is None


def test_project_live_run_continues_past_misses(monkeypatch, tmp_path):
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    pilot = run_path(str(scripts / "project_reuse_cases.py"))
    execute = pilot["execute"]
    settings = SimpleNamespace(
        api_bearer_token=None,
        mlflow_tracking_uri="http://mlflow",
        daytona_image="img_study",
        mlflow_experiment="study",
    )
    outcomes = {}

    class FakePilot:
        def __init__(self, client, tracker):
            self.sessions, self.projects = [], []

        async def call(self, method, path, **kwargs):
            assert path == "/api/settings"
            body = {
                "status": {
                    "daytona_image": "img_study",
                    "mlflow_experiment": settings.mlflow_experiment,
                }
            }
            return SimpleNamespace(json=lambda: body)

        async def follow_up(self, row):
            row.update(
                project_id="p",
                opened=[],
                run_id=row["attempt"],
                trace_id="tr",
                prompt_verified=True,
                trace_verified=True,
                submitted=True,
                usage={"input_tokens": 1, "output_tokens": 1},
                models=[{"cached": False}],
                heads_before=[],
                heads_after=[],
                verdict="awaiting_review",
            )
            row.update(outcomes.get(row["attempt"], {}))

    for name, value in {
        "Settings": lambda: settings,
        "MlflowClient": lambda uri: None,
        "Pilot": FakePilot,
    }.items():
        monkeypatch.setitem(execute.__globals__, name, value)
    monkeypatch.setattr("builtins.input", Mock(side_effect=AssertionError("prompted")))

    def live(rows, limit=None):
        report = {"rows": rows}
        args = SimpleNamespace(url="http://fleet", keep=True, limit=limit, output=tmp_path)
        asyncio.run(execute(args, report, lambda: None))
        return report

    rows = pilot["schedule"](pilot["FAMILIES"][:1], 1, 0)[:4]
    outcomes[rows[0]["attempt"]] = dict(verdict="incorrect_answer")
    outcomes[rows[1]["attempt"]] = dict(verdict="execution_failure", failure="model")
    report = live(rows, limit=3)
    assert [r["verdict"] for r in rows] == [
        "incorrect_answer",
        "execution_failure",
        "awaiting_review",
        "scheduled",
    ]
    assert report["servers"][0]["status"]["daytona_image"] == "img_study"

    rows = pilot["schedule"](pilot["FAMILIES"][:1], 1, 0)[:4]
    foreign = dict(project_id="other", file_id="f", historical=False)
    outcomes[rows[0]["attempt"]] = dict(opened=[foreign])
    with pytest.raises(RuntimeError, match="disclosure"):
        live(rows)
    assert rows[0]["halt"] == "disclosure"
    assert rows[0]["verdict"] == "blocked"
    assert {r["verdict"] for r in rows[1:]} == {"scheduled"}

    settings.daytona_image = "img_dev"
    with pytest.raises(ValueError, match="dedicated MLflow experiment"):
        live(pilot["schedule"](pilot["FAMILIES"][:1], 1, 0)[:1])
    settings.daytona_image = "img_study"
    for experiment in (pilot["DEFAULT_EXPERIMENT"], " Default ", " "):
        settings.mlflow_experiment = experiment
        with pytest.raises(ValueError, match="dedicated MLflow experiment"):
            live(pilot["schedule"](pilot["FAMILIES"][:1], 1, 0)[:1])


def test_project_live_resume_keeps_interrupted_attempts(monkeypatch, tmp_path):
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    pilot = run_path(str(scripts / "project_reuse_cases.py"))

    def args(output, **kwargs):
        values = dict(
            input_price=None,
            output_price=None,
            method=None,
            study=False,
            smoke=False,
            family=["ledger"],
            repeats=2,
            seed=0,
            review=None,
            resume=None,
            live=False,
            output=output,
        )
        return SimpleNamespace(**{**values, **kwargs})

    report = pilot["run"](args(tmp_path / "schedule.json"))
    report.update(live=True)
    report["rows"][0]["verdict"] = "running"
    saved = tmp_path / "stopped.json"
    saved.write_text(json.dumps(report))
    resumed = pilot["run"](args(tmp_path / "resumed.json", resume=saved, family=["inventory"]))
    assert resumed["families"] == {"ledger": resumed["summary"]}
    assert resumed["rows"][0]["verdict"] == "execution_failure"
    assert resumed["rows"][0]["error"] == "Interrupted"
    assert resumed["rows"][1]["verdict"] == "scheduled"
    assert resumed["resumed_from"] == [str(saved)]

    report["rows"][0]["halt"] = "overwrite"
    saved.write_text(json.dumps(report))
    with pytest.raises(ValueError, match="cannot be resumed"):
        pilot["run"](args(tmp_path / "halted.json", resume=saved))

    saved.write_text(json.dumps(dict(report, program_sha256="other")))
    with pytest.raises(ValueError, match="same program"):
        pilot["run"](args(tmp_path / "other.json", resume=saved))


@pytest.mark.parametrize(
    ("error_type", "done", "halt"),
    [
        ("AdapterParseError", True, None),
        ("TimeoutError", True, "infrastructure"),
        ("AdapterParseError", False, "infrastructure"),
    ],
)
async def test_project_failed_stream(monkeypatch, error_type, done, halt):
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    pilot = run_path(str(scripts / "project_reuse_cases.py"))
    row = dict(arm="A", attempt="test", variant="test", files=[], question="question")
    turn = SimpleNamespace(name="fleet.turn", parent_id=None, attributes={"error.type": error_type})
    root = SimpleNamespace(
        name="fleet.rlm.run",
        parent_id="turn",
        span_id="root",
        attributes={"fleet.depth": 0, "fleet.run_id": "run"},
        start_time_ns=1,
        end_time_ns=2,
    )
    trace = SimpleNamespace(
        info=SimpleNamespace(
            tags={"fleet.run_id": "run", "fleet.error.stage": "rlm"},
            trace_metadata={"mlflow.trace.session": "session"},
            token_usage={"input_tokens": 1, "output_tokens": 1},
        ),
        data=SimpleNamespace(spans=[turn, root]),
    )
    parts = [
        {
            "type": "data-turn-details",
            "data": {"completion": "failed", "trace_url": "traceId=tr-" + "a" * 32},
        },
        {"type": "data-run-activity", "data": {"kind": "model", "id": "m", "cached": False}},
    ]
    messages = [
        *pilot["chat_payload"]("question")["messages"],
        {"role": "assistant", "id": "run", "parts": parts},
    ]

    class FakePilot(pilot["Pilot"]):
        async def call(self, method, path, **kwargs):
            return SimpleNamespace(
                json=lambda: messages if path.endswith("/messages") else {"id": "project"}
            )

        async def session(self, label, project_id):
            return "session"

        async def heads(self, project_id):
            return []

        async def post(self, *args, **kwargs):
            text = 'data: {"type":"error","errorText":"failed"}\n\n'
            return SimpleNamespace(is_success=True, text=text + ("data: [DONE]" if done else ""))

    runner = FakePilot(None, SimpleNamespace(get_trace=lambda _: trace))
    runner.client = runner
    await runner.follow_up(row)
    assert row["verdict"] == "execution_failure"
    assert pilot["blocking"](row) == halt


@pytest.mark.parametrize("settles", [True, False])
async def test_project_usage_waits_for_trace_ownership(monkeypatch, settles):
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    pilot = run_path(str(scripts / "project_reuse_cases.py"))

    async def no_wait(_):
        return None

    monkeypatch.setattr(pilot["asyncio"], "sleep", no_wait)
    root = SimpleNamespace(
        name="fleet.rlm.run",
        parent_id="turn",
        span_id="root",
        attributes={"fleet.depth": 0, "fleet.run_id": "run"},
        start_time_ns=1,
        end_time_ns=2,
    )

    def trace(session):
        return SimpleNamespace(
            info=SimpleNamespace(
                tags={"fleet.run_id": "run"},
                trace_metadata={"mlflow.trace.session": session} if session else {},
                token_usage={"input_tokens": 3, "output_tokens": 2},
            ),
            data=SimpleNamespace(spans=[root]),
        )

    # Async export can expose the spans before the session metadata.
    reads = iter([trace(None), trace("session" if settles else "other")] + [trace("other")] * 8)
    runner = pilot["Pilot"](None, SimpleNamespace(get_trace=lambda _: next(reads)))
    row = dict(trace_id="tr-1", run_id="run", session_id="session")
    if settles:
        usage = await runner.usage(row)
        assert usage["input_tokens"] == 3
        assert row["trace_verified"] is True
    else:
        with pytest.raises(ValueError, match="does not belong"):
            await runner.usage(row)
        assert "trace_verified" not in row


@pytest.fixture
def migration(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import daytona_migration_cases

    return daytona_migration_cases


def test_migration_trace_waits_for_owner_and_requires_usage(migration, monkeypatch):
    turn = {"started_ms": 4000, "run_id": "ours"}
    cases = [{"turns": [turn]}]
    info = SimpleNamespace(tags={}, trace_id="matched", token_usage=None)
    root = SimpleNamespace(attributes={"fleet.run_id": "ours"})
    trace = SimpleNamespace(
        info=info,
        data=SimpleNamespace(
            spans=[
                SimpleNamespace(
                    name="daytona.python.execute",
                    span_id="a",
                    parent_id=None,
                    start_time_ns=1,
                    end_time_ns=2,
                    status=SimpleNamespace(status_code="OK"),
                    attributes={},
                )
            ]
        ),
    )
    tracker = Mock()
    tracker.search_traces.return_value = [trace]
    monkeypatch.setattr(migration, "workspace_trace_root", lambda _: root)
    monkeypatch.setattr(migration, "workspace_trace_usage", lambda *_: (None, 1))
    monkeypatch.setattr(migration, "_verify_trace", lambda *_: None)
    for tags in ({}, {"fleet.run_id": "foreign"}, {"fleet.run_id": "ours"}):
        info.tags = tags
        assert "trace_id" not in turn
        migration._attach_traces(tracker, "1", cases, final=False)
    # Usage can arrive in a later span batch, so an early poll leaves the turn open.
    assert "trace_id" not in turn
    migration._attach_traces(tracker, "1", cases)
    assert turn["trace_id"] == "matched"
    assert turn["trace_error"] == "Missing model usage"
    assert tracker.search_traces.call_count == 4


def test_migration_trace_accepts_usage_from_a_later_batch(migration, monkeypatch):
    turn = {"started_ms": 4000, "run_id": "ours"}
    info = SimpleNamespace(tags={"fleet.run_id": "ours"}, trace_id="t", token_usage=None)
    span = SimpleNamespace(
        name="daytona.python.execute",
        span_id="a",
        parent_id=None,
        start_time_ns=1,
        end_time_ns=2,
        status=SimpleNamespace(status_code="OK"),
        attributes={},
    )
    trace = SimpleNamespace(info=info, data=SimpleNamespace(spans=[span]))
    tracker = Mock()
    tracker.search_traces.return_value = [trace]
    root = SimpleNamespace(attributes={"fleet.run_id": "ours"})
    monkeypatch.setattr(migration, "workspace_trace_root", lambda _: root)
    monkeypatch.setattr(migration, "_verify_trace", lambda *_: None)
    usage = iter([(None, 0), ({"input_tokens": 3, "output_tokens": 2}, 1)])
    monkeypatch.setattr(migration, "workspace_trace_usage", lambda *_: next(usage))
    migration._attach_traces(tracker, "1", [{"turns": [turn]}], final=False)
    assert "trace_id" not in turn
    migration._attach_traces(tracker, "1", [{"turns": [turn]}], final=False)
    assert turn["trace_id"] == "t" and turn["model_calls"] == 1
    assert "trace_error" not in turn


async def test_migration_keeps_setup_and_cleanup_failures(migration, monkeypatch, tmp_path):
    from contextlib import nullcontext

    import httpx

    def reply(request):
        if request.url.path == "/api/settings":
            return httpx.Response(
                200,
                json={
                    "effective": dict.fromkeys(
                        (
                            "llm_model",
                            "sub_llm_model",
                            "decision_model",
                            "rlm_max_iters",
                            "rlm_max_llm_calls",
                            "rlm_max_depth",
                            "rlm_max_output_chars",
                        ),
                        1,
                    ),
                    "status": {"mlflow_experiment": "test"},
                },
            )
        if request.url.path == "/api/sessions":
            if b"reconciliation" in request.content:
                return httpx.Response(503)
            return httpx.Response(201, json={"id": "created"})
        return httpx.Response(500)

    client = httpx.AsyncClient(base_url="http://test", transport=httpx.MockTransport(reply))
    monkeypatch.setattr(migration.httpx, "AsyncClient", lambda **_: client)
    monkeypatch.setattr(
        migration,
        "Settings",
        lambda: SimpleNamespace(mlflow_tracking_uri="test", api_bearer_token=None),
    )
    monkeypatch.setattr(migration, "make_daytona_client", lambda _: nullcontext())
    monkeypatch.setattr(migration.mlflow, "set_tracking_uri", lambda _: None)
    tracker = Mock()
    tracker.get_experiment_by_name.return_value.experiment_id = "1"
    monkeypatch.setattr(migration.mlflow, "MlflowClient", lambda: tracker)
    assert not await migration.run_daytona_migration("http://test", tmp_path, 1)
    report = json.loads((tmp_path / "daytona-v2.json").read_text())
    assert report["complete"] is True
    first, second = report["rows"]
    assert first["error"] and first["cleanup_error"] and first["cleanup_http"] == 500
    assert second["error"].startswith("Session creation") and second["cleanup_http"] is None
    assert not first["passed"] and not second["passed"]
