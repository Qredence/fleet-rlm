"""Dataset validation, scoring, isolated workers and activation of tuned programs."""

from __future__ import annotations

import asyncio
import concurrent.futures
import gc
import io
import json
import subprocess
import sys
import threading
import warnings
from contextlib import asynccontextmanager, suppress
from importlib.metadata import version
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from types import SimpleNamespace as Case
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import dspy
import pytest
from dspy import AdapterParseError
from dspy.lm15 import Message, Response, Usage
from dspy.utils.dummies import DummyLM
from fastapi import HTTPException
from pydantic import SecretStr, ValidationError
from sqlalchemy import delete
from support.models import FakeMemoryLM, FakeSkillLM
from support.sandbox import LocalSandbox
from support.workspace import PAYLOAD

from fleet_rlm.api import optimize as http_optimize
from fleet_rlm.config import Settings
from fleet_rlm.db import models
from fleet_rlm.db import optimize as db_optimize
from fleet_rlm.llm import catalog, credentials, factory, resolution
from fleet_rlm.memory import service as memories
from fleet_rlm.memory.module import (
    DistillMemory,
    MemoryCalibration,
    MemoryGate,
    consolidate_memory,
    memory_calibration,
    memory_criteria_sha256,
    memory_gate,
)
from fleet_rlm.optimize import cases, judge, metrics, programs, worker
from fleet_rlm.optimize import datasets as optimize_datasets
from fleet_rlm.optimize import jobs as optimize_runs
from fleet_rlm.optimize.jobs import Job
from fleet_rlm.resources import PROJECT_ROOT
from fleet_rlm.rlm import agent, tools
from fleet_rlm.sandbox import daytona as daytona_host
from fleet_rlm.sandbox import files as sandbox_files
from fleet_rlm.skills import registry as skills_registry
from fleet_rlm.skills import router as skills_router
from fleet_rlm.skills.registry import SkillRegistry
from fleet_rlm.skills.router import build_skill_selector, unavailable_skill_selection
from fleet_rlm.turn import routing


def test_a_lineage_stays_together_and_kinds_are_spread():
    cases = [Case(task=(kind, n), lineage=f"{kind}{n // 2}") for kind in "ab" for n in range(20)]
    train, held_out = optimize_datasets.split_cases("skills", cases, kind=lambda case: case.task[0])
    assert {case.lineage for case in train}.isdisjoint(case.lineage for case in held_out)
    assert [sum(case.task[0] == kind for case in held_out) for kind in "ab"] == [6, 6]
    with pytest.raises(ValueError, match="Nothing is left for val, holdout"):
        optimize_datasets.split_cases("agent", [Case(task=n, lineage="same") for n in range(5)])


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (b"\xff", "UTF-8"),
        (b"\n\n", "needs more rows"),
        (b"[1]\n", "Line 1: each JSONL line must be a JSON object"),
        (b'{"task": "a"}\n{nope\n', "Line 1"),
        (b'{"task": "a", "answer": "b", "worth_saving": true}\n{nope\n', "Line 2: invalid JSON"),
        (b'{"task": "a", "answer": "b", "worth_saving": true}\n', "needs more rows"),
    ],
)
def test_an_upload_says_what_is_wrong(raw, error):
    with pytest.raises(optimize_datasets.DatasetValidationError, match=error):
        optimize_datasets.read_dataset(raw, "memory")


@pytest.mark.parametrize(
    ("program", "rows", "error"),
    [
        ("memory", '{"task":"a","worth_saving":"false"}', "Line 1: worth_saving"),
        ("memory", '{"task":"a","worth_saving":0}', "Line 1: worth_saving"),
        ("memory", '{"task":"a"}', "Line 1: worth_saving"),
        ("memory", '{"task":"a","worth_saving":false,"action":"insert"}', "action conflicts"),
        ("memory", '{"task":"a","worth_saving":true,"action":"update"}', "existing memory"),
        (
            "memory",
            '{"task":"a","worth_saving":true,"existing_memories":[{"content":"x","approved":"false"}]}',
            "Line 1: existing_memories.0.approved",
        ),
        ("skills", '{"task":"a","needs_skill":"false"}', "Line 1: needs_skill"),
        (
            "skills",
            '{"task":"a","expected_skill":"xlsx","needs_skill":null}',
            "Line 1: needs_skill",
        ),
        ("skills", '{"task":"a","project":"false"}', "Line 1: project"),
        ("agent", '{"task":"a","answer":"a","memories":"text"}', "Line 1: memories"),
        ("agent", '{"task":"a","answer":"a","memories":[""]}', "Line 1: memories.0"),
        ("agent", '{"task":"a","answer":"a","memories":[123]}', "Line 1: memories.0"),
        ("agent", '{"task":"a","answer":"a","id":""}', "Line 1: id"),
        ("agent", '{"task":"a","answer":"a","id":"   "}', "Line 1: id"),
        ("agent", '{"task":"a","answer":"a","id":123}', "Line 1: id"),
        ("agent", '{"answer":"a"}', "Line 1: task"),
        ("agent", '{"task":"a"}', "Line 1: 'answer' must be a nonempty string"),
        (
            "agent",
            '{"task":"a","verifier":{"type":"json","expected":{"a":1},"strict_json":"false"}}',
            "Line 1: verifier.strict_json",
        ),
        (
            "agent",
            '{"task":"a","answer":"a","id":"row-2"}\n\n{"task":"b","answer":"b"}',
            "Line 3: id 'row-2' is used twice",
        ),
    ],
)
def test_dataset_rejects_malformed_labels_and_duplicate_ids(program, rows, error):
    with pytest.raises(optimize_datasets.DatasetValidationError, match=error):
        optimize_datasets.read_dataset(rows.encode(), program)


def test_worker_conversions_validate_stored_rows_and_preserve_valid_defaults(settings):
    registry = skills_registry.SkillRegistry.load(PROJECT_ROOT / "skills")

    # Memory worker conversion: valid false and strict validation on stored rows.
    valid_memory = programs.memory_examples(
        [
            {
                "task": "Skip",
                "answer": "No",
                "worth_saving": False,
                "existing_memories": [{"content": "prior", "approved": False}],
            }
        ]
    )
    assert valid_memory[0].worth_saving is False
    assert valid_memory[0].action == "skip"
    assert valid_memory[0].existing_memories[0]["status"] == "pending"

    for bad_memory, expected in [
        ({"task": "a", "worth_saving": "false"}, "Row:1: worth_saving"),
        ({"task": "a", "worth_saving": False, "action": "insert"}, "action conflicts"),
        ({"task": "a", "worth_saving": True, "action": "update"}, "existing memory"),
        (
            {
                "task": "a",
                "worth_saving": True,
                "existing_memories": [{"content": "x", "approved": "false"}],
            },
            "Row:1: existing_memories.0.approved",
        ),
    ]:
        with pytest.raises(optimize_datasets.DatasetValidationError, match=expected):
            programs.memory_examples([bad_memory])

    # Skill worker conversion: explicit false, omitted needs_skill inference, strict booleans.
    valid_skills = programs.skill_examples(
        [
            {"task": "Spreadsheet", "expected_skill": "xlsx", "project": False},
            {"task": "Plain", "expected_skill": None, "project": False},
            {"task": "Disabled", "expected_skill": "xlsx", "needs_skill": False},
        ],
        registry,
        settings,
    )
    assert [ex.needs_skill for ex in valid_skills] == [True, False, False]
    assert [ex.expected_skill for ex in valid_skills] == ["xlsx", None, None]
    assert all(ex.project is False for ex in valid_skills)

    for bad_skill, expected in [
        ({"task": "a", "needs_skill": "false"}, "Row:1: needs_skill"),
        ({"task": "a", "project": "false"}, "Row:1: project"),
    ]:
        with pytest.raises(optimize_datasets.DatasetValidationError, match=expected):
            programs.skill_examples([bad_skill], registry, settings)

    # Agent worker conversion: omitted/null memories, valid strict_json=False, invalid stored rows.
    examples, agent_map = programs.agent_cases(
        [
            {
                "task": "One",
                "verifier": {"type": "json", "expected": {"x": 1}, "strict_json": False},
            },
            {"task": "Two", "answer": "ok", "memories": None},
        ],
        registry,
    )
    assert [ex.case_id for ex in examples] == ["row-1", "row-2"]
    assert agent_map["row-1"].memories == []
    assert agent_map["row-2"].memories == []

    for bad_agent, expected in [
        ([{"task": "a", "answer": "a", "memories": "text"}], "Row:1: memories"),
        ([{"task": "a", "answer": "a", "memories": [""]}], "Row:1: memories.0"),
        ([{"task": "a", "answer": "a", "memories": [123]}], "Row:1: memories.0"),
        ([{"task": "a", "answer": "a", "id": "   "}], "Row:1: id"),
        ([{"task": "a", "answer": "a", "id": 123}], "Row:1: id"),
        (
            [{"task": "a", "answer": "a", "id": "row-2"}, {"task": "b", "answer": "b"}],
            "Row:2: the ID 'row-2' is used twice",
        ),
    ]:
        with pytest.raises((optimize_datasets.DatasetValidationError, ValueError), match=expected):
            programs.agent_cases(bad_agent, registry)


async def test_rejected_dataset_upload_returns_422_without_persisting(offline, monkeypatch):
    begins = 0

    @asynccontextmanager
    async def fail_begin():
        nonlocal begins
        begins += 1
        raise AssertionError("Rejected dataset uploads must not open a DB write transaction")
        yield

    monkeypatch.setattr(offline.store, "begin", fail_begin)
    start_run = AsyncMock()
    monkeypatch.setattr(optimize_runs, "start", start_run)

    response = await offline.client.post(
        f"{URL}/datasets",
        data={"program": "memory", "name": "Bad upload"},
        files={"file": ("bad.jsonl", b'{"task":"a","worth_saving":"false"}\n')},
    )

    assert response.status_code == 422
    assert "Line 1: worth_saving" in response.json()["detail"]
    assert begins == 0
    assert offline.store.checkouts == 0
    start_run.assert_not_awaited()


@pytest.mark.parametrize(
    "secret",
    [
        "napi_1234567890abcdef",
        "AKIAIOSFODNN7EXAMPLE",
        "-----BEGIN RSA PRIVATE KEY----- MIIEowIBAAKCAQEA -----END RSA PRIVATE KEY-----",
        "https://alice:supersecret@proxy.example.com/path",
        "xai-abcdef1234567890",
        "gsk_1234567890abcdefghij",
        "https://api.example.com/v1?api_key=my_secret_token_99",
    ],
    ids=["neon", "aws", "private-key", "userinfo", "xai", "groq", "query"],
)
def test_an_upload_with_a_secret_is_refused(secret):
    raw = json.dumps({"task": secret, "answer": "", "worth_saving": False}).encode()
    with pytest.raises(
        optimize_datasets.DatasetValidationError, match="credentials or API keys"
    ) as error:
        optimize_datasets.read_dataset(raw, "memory")
    assert secret not in str(error.value)


def test_an_agent_upload_needs_a_verifier_that_works():
    row = {"task": "Count", "verifier": {"type": "exact", "expected": "3"}}
    raw = "\n".join([json.dumps(row)] * 3).encode()
    assert optimize_datasets.read_dataset(raw, "agent") == [row] * 3
    broken = json.dumps(row | {"verifier": {"type": "unknown"}}).encode()
    with pytest.raises(optimize_datasets.DatasetValidationError, match="Line 1: verifier"):
        optimize_datasets.read_dataset(broken, "agent")


def test_shipped_agent_cases_reject_a_wrong_answer():
    from fleet_rlm.optimize import jobs as optimize_runs

    examples, cases = programs.agent_cases(
        optimize_runs.builtin_rows("agent"),
        skills_registry.SkillRegistry.load(PROJECT_ROOT / "skills"),
    )
    assert len(examples) == len(cases) == 34
    example = next(case for case in examples if case.case_id == "web-truncated-triage")
    result = metrics.rlm_metric(example, dspy.Prediction(answer="deliberately wrong"))
    assert result.score == 0 and not result.outcome.passed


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
    assert metrics.rlm_metric(gold, dspy.Prediction(answer=answer)).score == 0.0
    assert (
        metrics.rlm_metric(gold, dspy.Prediction(answer='{"source":"verified#p2","count":1}')).score
        == 1.0
    )


def test_rubric_rejects_an_extra_unsupported_citation_before_judging(monkeypatch):
    allowed = "https://example.test/ledger#p2"
    monkeypatch.setattr(judge, "_judge_rubric", lambda *_args: (1.0, "Verified."))
    gold = dspy.Example(
        verifier={"type": "rubric", "allowed_urls": [allowed], "required_urls": [allowed]}
    )
    credited = f"The ledger supports it [{allowed}]."
    assert metrics.rlm_metric(gold, dspy.Prediction(answer=credited)).score == 1.0
    result = metrics.rlm_metric(
        gold, dspy.Prediction(answer=credited + " See https://example.test/fabricated.")
    )
    assert result.score == 0.0
    assert "Unsupported citations" in result.feedback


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
        optimize_datasets.parse_verifier({"type": "artifact", "artifacts": {"report.md": check}})
    assert error.value.errors()[0]["loc"][:3] == ("artifact", "artifacts", "report.md")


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
        result = metrics.rlm_metric(example, dspy.Prediction(answer=answer, artifacts=artifacts))
        assert result.outcome.passed is passed
        assert result.score == float(passed)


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
        optimize_datasets.RubricVerifier(type="rubric"),
        "Ref",
        "Actual",
        dspy.LM("openai/judge"),
    )
    assert (score, passed) == (0.0, False)
    assert "Judge output could not be parsed" in notes


def _raw_json_lm(payloads: list[str]) -> tuple[dspy.LM, list[int]]:
    calls = [0]

    class Engine:
        def complete(self, request):
            payload = payloads[calls[0]]
            calls[0] += 1
            return Response(
                id=None,
                model=request.model,
                message=Message.assistant(payload),
                finish_reason="stop",
                usage=Usage(),
            )

    return (
        dspy.LM(model="openai/judge", model_type="chat", cache=False, engine=Engine()),
        calls,
    )


@pytest.mark.parametrize(
    ("raw_score", "expected", "passed"),
    [("0", 0.0, False), ("0.8", 0.8, True), ("1", 1.0, True)],
)
def test_rubric_accepts_valid_scores_in_one_call(raw_score: str, expected: float, passed: bool):
    lm, calls = _raw_json_lm([f'{{"critique": "Checked", "score": {raw_score}}}'])
    verifier = optimize_datasets.RubricVerifier(type="rubric", required_facts=["evidence"])
    score, ok, notes = judge.verify_rubric(
        dspy.Example(task="Task"), verifier, "Ref", "evidence", lm
    )
    assert (score, ok) == (expected, passed)
    assert isinstance(score, float)
    assert calls == [1]
    assert "Checked" in notes


@pytest.mark.parametrize(
    "bad_score", ["true", "false", "-0.1", "40", '"40"', '"0.8"', "NaN", "Infinity"]
)
def test_rubric_rejects_invalid_scores_through_dspy_adapter(bad_score: str):
    lm, calls = _raw_json_lm(
        [
            f'{{"critique": "Bad", "score": {bad_score}}}',
            '{"critique": "Good", "score": 0.8}',
        ]
    )
    verifier = optimize_datasets.RubricVerifier(type="rubric", required_facts=["evidence"])
    gold = dspy.Example(task="Task")
    score, passed, notes = judge.verify_rubric(gold, verifier, "Ref", "evidence", lm)
    assert (score, passed) == (0.8, True)
    assert calls == [2]
    assert "Good" in notes


def test_rubric_retry_exhaustion_guards_and_forbidden_claims():
    gold = dspy.Example(task="Task")
    verifier = optimize_datasets.RubricVerifier(
        type="rubric",
        required_facts=["fact-a"],
        required_urls=["https://example.com/a"],
        forbidden_claims=["fabricated"],
    )

    # Malformed JSON followed by an out-of-range score exhausts the single retry.
    lm_fail, fail_calls = _raw_json_lm(["not json", '{"critique": "High", "score": 40}'])
    score, passed, notes = judge.verify_rubric(
        gold, verifier, "Ref", "fact-a https://example.com/a", lm_fail
    )
    assert (score, passed) == (0.0, False)
    assert fail_calls == [2]
    assert "Judge output could not be parsed" in notes

    # One of two guards met scales the judge score by 0.5 and fails the check.
    lm_partial, partial_calls = _raw_json_lm(['{"critique": "Full", "score": 1}'])
    score, passed, notes = judge.verify_rubric(gold, verifier, "Ref", "fact-a only", lm_partial)
    assert (score, passed) == (0.5, False)
    assert isinstance(score, float)
    assert partial_calls == [1]
    assert "Missing required URLs" in notes

    # Zero guards met skips the judge entirely.
    lm_unused, unused_calls = _raw_json_lm(['{"critique": "Unused", "score": 1}'])
    score, passed, notes = judge.verify_rubric(gold, verifier, "Ref", "unrelated", lm_unused)
    assert (score, passed) == (0.0, False)
    assert unused_calls == [0]
    assert "Missing required facts" in notes

    # Matching a forbidden claim skips the judge entirely.
    score, passed, notes = judge.verify_rubric(
        gold, verifier, "Ref", "fact-a https://example.com/a fabricated", lm_unused
    )
    assert (score, passed) == (0.0, False)
    assert unused_calls == [0]
    assert "matched forbidden claim" in notes

    # A rubric with no guards still invokes the judge.
    lm_open, open_calls = _raw_json_lm(['{"critique": "Solid", "score": 0.8}'])
    score, passed, notes = judge.verify_rubric(
        gold, optimize_datasets.RubricVerifier(type="rubric"), "Ref", "answer", lm_open
    )
    assert (score, passed) == (0.8, True)
    assert open_calls == [1]
    assert "Solid" in notes


EXACT_MODEL = "typesafe:jev-1.14.0"


def _job(settings, program, rows, *, kind="optimize", **extra) -> Job:
    roles = optimize_runs._ROLES[program]
    extra.setdefault(
        "providers", {role: resolution.resolve_env_role_config(settings, role) for role in roles}
    )
    return Job(
        program=program,
        kind=kind,
        rows=rows,
        settings=optimize_runs._worker_settings(settings, program),
        **extra,
    )


def _run(job: Job) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Run a job in this process. Returns the result and the progress it reported."""
    stream = io.StringIO()
    result = worker.run_job(job, worker.Reporter(stream))
    json.dumps(result)
    return result, [json.loads(line)["progress"] for line in stream.getvalue().splitlines()]


def _memory_rows() -> list[dict[str, Any]]:
    return [
        {
            "task": f"{'Remember' if save else 'Compute'} item {index}",
            "answer": "Done",
            "worth_saving": save,
            "action": "insert" if save else "skip",
            "split": "train" if index < 6 else "holdout",
        }
        for index in range(9)
        for save in (True, False)
    ]


class PolicyLM(DummyLM):
    """Submits the right answer once its instructions say how. Reflection writes that line."""

    LESSON = "Submit the word right."

    def __init__(self):
        super().__init__([], follow_examples=True)

    def _use_example(self, messages):
        rules = messages[0]["content"]
        if "new_instruction" in rules:
            return self._format_answer_fields({"new_instruction": self.LESSON})
        word = "right" if self.LESSON in rules else "wrong"
        return self._format_answer_fields({"plan": "Submit", "code": f"SUBMIT({word!r}, [])"})


@pytest.fixture
def local_sandbox(monkeypatch, tmp_path):
    """Agent cases run in a local process instead of Daytona."""

    @asynccontextmanager
    async def ephemeral(*_args):
        yield LocalSandbox(tmp_path)

    @asynccontextmanager
    async def client(*_args):
        yield None

    monkeypatch.setattr(daytona_host, "make_daytona_client", client)
    monkeypatch.setattr(daytona_host, "ephemeral_sandbox", ephemeral)
    monkeypatch.setattr(sandbox_files, "stage_workspace_bytes", AsyncMock(return_value=[]))
    monkeypatch.setattr(sandbox_files, "stage_bundled_skill_files", AsyncMock(return_value={}))
    monkeypatch.setattr(sandbox_files, "collect_workspace_artifacts", AsyncMock(return_value={}))


def _agent_rows() -> list[dict[str, Any]]:
    return [
        {
            "id": f"case-{index}",
            "lineage": f"line-{index}",
            "split": ("train", "train", "train", "val", "holdout", "holdout")[index],
            "task": f"Answer question {index}",
            "answer": "right",
            "verifier": {"type": "exact", "expected": "right"},
        }
        for index in range(6)
    ]


def test_gepa_improves_the_agent_through_the_chat_code(settings, local_sandbox, monkeypatch):
    lm, gepa = PolicyLM(), dspy.GEPA
    monkeypatch.setattr(factory, "role_lm", lambda *_, **__: lm)
    monkeypatch.setattr(
        dspy, "GEPA", lambda **options: gepa(**options | {"auto": None, "max_metric_calls": 12})
    )
    result, progress = _run(_job(settings, "agent", _agent_rows()))

    assert result["scores"] == {"cases": 2, "before": 0.0, "after": 100.0}
    assert [case["id"] for case in result["cases"]] == ["case-4", "case-5"]
    assert {(case["before"], case["after"]) for case in result["cases"]} == {(0.0, 100.0)}
    assert [change["name"] for change in result["changes"]] == ["generate_action"]
    assert PolicyLM.LESSON in result["changes"][0]["after"]
    stages = list(dict.fromkeys(line["stage"] for line in progress))
    assert stages == ["Scoring the version in use", "Improving", "Scoring the new version"]
    assert progress[-1] == {"stage": stages[-1], "total": 2, "cases": 2}

    # The saved version stamps DSPy version, starts from its new score, and chat can load it.
    assert result["state"]["dspy_version"] == version("dspy")
    saved = json.loads(json.dumps(result["state"]))
    again, _ = _run(_job(settings, "agent", _agent_rows(), kind="evaluate", state=saved))
    assert again["scores"] == {"cases": 2, "before": 100.0} and again["state"] is None


def test_case_loop_shares_one_daytona_client_and_closes_after_sandbox_cleanup(
    settings, monkeypatch
):
    events: list[str] = []
    client_token = object()

    @asynccontextmanager
    async def fake_client(_settings):
        events.append("client_enter")
        try:
            yield client_token
        finally:
            events.append("client_exit")

    monkeypatch.setattr(daytona_host, "make_daytona_client", fake_client)

    with cases.case_loop(settings) as run:
        seen_clients = [
            run(_return_client),
            run(_return_client),
            run(_return_client),
        ]
    assert seen_clients == [client_token, client_token, client_token]
    assert events == ["client_enter", "client_exit"]

    # Cancelling while a case is mid-flight runs sandbox cleanup BEFORE closing the shared client.
    events.clear()
    started = asyncio.Event()

    async def slow_case(_client):
        started.set()
        try:
            await asyncio.sleep(60)
        finally:
            events.append("sandbox_cleanup")
        return dspy.Prediction(answer="never")

    async def wait_started(_client):
        await started.wait()
        return dspy.Prediction(answer="started")

    with cases.case_loop(settings) as run:
        worker_thread = Thread(target=lambda: _swallow(lambda: run(slow_case)))
        worker_thread.start()
        # Wait until the case has acquired the shared client and entered its try block.
        run(wait_started)
    worker_thread.join(timeout=5)
    assert events == ["client_enter", "sandbox_cleanup", "client_exit"]


def test_case_loop_prevents_toctou_deadlock_on_loop_close(settings, monkeypatch):
    orig_close = asyncio.BaseEventLoop.close
    orig_schedule = cases._schedule_case
    entered_close = threading.Event()
    worker_done = threading.Event()
    outcome: dict[str, Any] = {}

    def hooked_close(self):
        entered_close.set()
        worker_done.wait(timeout=2.0)
        return orig_close(self)

    # Ordering 1: worker calls run() while BaseEventLoop.close() is poised to close the loop.
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        monkeypatch.setattr(asyncio.BaseEventLoop, "close", hooked_close)
        run_ref: list[cases.Run] = []

        def owner():
            with cases.case_loop(settings) as run:
                run_ref.append(run)

        owner_thread = Thread(target=owner)
        owner_thread.start()
        try:
            assert entered_close.wait(timeout=2.0)
            try:
                run_ref[0](_return_client)
            except (Exception, asyncio.CancelledError) as exc:
                outcome["err"] = exc
            finally:
                worker_done.set()
        finally:
            owner_thread.join(timeout=5.0)
        gc.collect()
    assert isinstance(outcome.get("err"), RuntimeError)
    assert str(outcome["err"]) == "The run is stopping"
    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]

    # Ordering 2: worker acquires submit_lock just before shutdown and schedules right as
    # case_loop's finally tries to stop; shutdown waits for submit_lock so loop.close() cannot
    # drop the queued callback or deadlock future.result().
    entered_schedule = threading.Event()
    allow_schedule = threading.Event()
    close_reached = threading.Event()
    race_outcome: dict[str, Any] = {}

    def delayed_schedule(loop, coro):
        entered_schedule.set()
        allow_schedule.wait(timeout=2.0)
        return orig_schedule(loop, coro)

    def tracking_close(self):
        close_reached.set()
        return orig_close(self)

    @asynccontextmanager
    async def noop_client(_settings):
        yield object()

    monkeypatch.setattr(daytona_host, "make_daytona_client", noop_client)
    monkeypatch.setattr(asyncio.BaseEventLoop, "close", tracking_close)
    monkeypatch.setattr(cases, "_schedule_case", delayed_schedule)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        with cases.case_loop(settings) as run:

            def worker():
                try:
                    race_outcome["val"] = run(_return_client)
                except (Exception, asyncio.CancelledError) as exc:
                    race_outcome["err"] = exc

            worker_thread = Thread(target=worker)
            worker_thread.start()
            assert entered_schedule.wait(timeout=2.0)

            def release_after_exit_starts():
                # Give the main thread a moment to block on submit_lock in case_loop's finally.
                threading.Event().wait(0.05)
                race_outcome["closed_early"] = close_reached.is_set()
                allow_schedule.set()

            releaser = Thread(target=release_after_exit_starts)
            releaser.start()
        releaser.join(timeout=5.0)
        assert race_outcome.get("closed_early") is False
        worker_thread.join(timeout=5.0)
        assert not worker_thread.is_alive()
        gc.collect()
    assert close_reached.is_set()
    assert "val" in race_outcome or isinstance(
        race_outcome.get("err"),
        (RuntimeError, concurrent.futures.CancelledError, asyncio.CancelledError),
    )
    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]


async def _return_client(client):
    return client


def _swallow(fn):
    with suppress(Exception):
        fn()


def test_worker_and_datasets_import_without_db_or_storage():
    code = (
        "import json, sys\n"
        "import fleet_rlm.optimize.datasets\n"
        "import fleet_rlm.optimize.programs\n"
        "import fleet_rlm.optimize.specs\n"
        "import fleet_rlm.optimize.worker\n"
        "forbidden = (\n"
        "    'fleet_rlm.db', 'fleet_rlm.optimize.jobs', 'fleet_rlm.storage',\n"
        "    'sqlalchemy', 'alembic', 'psycopg', 'boto3', 'botocore',\n"
        ")\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules\n"
        "    if any(name == bad or name.startswith(f'{bad}.') for bad in forbidden)\n"
        ")\n"
        "print(json.dumps(loaded))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(completed.stdout) == []


def test_a_case_that_stops_with_an_error_scores_zero(settings, local_sandbox, monkeypatch):
    lm = PolicyLM()
    monkeypatch.setattr(factory, "role_lm", lambda *_, **__: lm)
    solve = programs.AgentCases.forward

    def forward(self, task, case_id):
        if case_id == "case-4":
            raise RuntimeError("The sandbox is gone")
        return solve(self, task, case_id)

    monkeypatch.setattr(programs.AgentCases, "forward", forward)
    result, _ = _run(_job(settings, "agent", _agent_rows(), kind="evaluate"))
    assert result["cases"][0]["feedback"] == "The case stopped with an error."
    assert result["cases"][0]["before"] == 0.0
    assert result["cases"][1]["feedback"] != result["cases"][0]["feedback"]

    def fail_all(self, task, case_id):
        raise RuntimeError("Every sandbox failed")

    monkeypatch.setattr(programs.AgentCases, "forward", fail_all)
    with pytest.raises(Exception, match="Execution cancelled due to errors"):
        _run(_job(settings, "agent", _agent_rows(), kind="evaluate"))


def test_reanchor_tunes_the_memory_gate(settings, monkeypatch):
    # The gate is sure of 0.45, below its default threshold, for every turn worth saving.
    lm = FakeMemoryLM(remember=0.45).copy(model=EXACT_MODEL)
    monkeypatch.setattr(dspy, "LM", lambda _model, **_kwargs: lm)
    result, _ = _run(_job(settings, "memory", _memory_rows()))

    assert result["scores"]["after"] > result["scores"]["before"]
    assert "worth_saving threshold" in [change["name"] for change in result["changes"]]
    calibration = MemoryCalibration.model_validate(result["state"])
    assert calibration.version == 2
    assert calibration.decision_model == EXACT_MODEL
    assert calibration.criteria_sha256 == memory_criteria_sha256()
    assert calibration.dspy_version == version("dspy")
    assert "gate" not in result["state"]
    restored = memory_gate(result["state"], EXACT_MODEL)
    assert restored.fields == calibration.fields
    assert restored.signature.instructions == MemoryGate.instructions
    assert result["cases"][0]["feedback"].startswith("Expected insert. Chose")

    rows, state = _memory_rows(), result["state"]
    kept, _ = _run(_job(settings, "memory", rows, kind="evaluate", state=state))
    assert kept["scores"]["before"] == result["scores"]["after"]
    # Another model, a stale criteria digest, or legacy v1 state falls back to defaults.
    for ignored_state in (
        state | {"decision_model": "typesafe:jev-1.13.0"},
        state | {"criteria_sha256": "0" * 64},
        {"decision_model": EXACT_MODEL, "gate": restored.dump_state()},
    ):
        default, _ = _run(_job(settings, "memory", rows, kind="evaluate", state=ignored_state))
        assert default["scores"]["before"] == result["scores"]["before"]


def test_reanchor_tunes_the_skill_selector(settings, monkeypatch):
    registry = skills_registry.SkillRegistry.load(settings.skills_dir)

    def route(task, name):
        wanted = name == "charts" and "chart" in task["current_request"]
        return 0.45 if wanted else 0.05

    lm = FakeSkillLM(registry, route)
    monkeypatch.setattr(dspy, "LM", lambda _model, **_kwargs: lm)
    rows = [
        {
            "task": f"{'Plot a chart' if wanted else 'Say hello'} {index}",
            "expected_skill": "charts" if wanted else None,
            "split": "train" if index < 6 else "holdout",
        }
        for index in range(9)
        for wanted in (True, False)
    ]
    result, _ = _run(_job(settings, "skills", rows))
    assert result["scores"]["after"] == 100.0 > result["scores"]["before"]
    assert [change["name"] for change in result["changes"]] == ["charts threshold"]
    assert result["cases"][0]["feedback"] == "Expected charts. Chose charts."
    skills_router.SkillCalibration.model_validate(result["state"])


def test_a_gate_is_tuned_only_for_an_exact_model(settings, monkeypatch):
    monkeypatch.setattr(dspy, "LM", lambda _model, **_kwargs: FakeMemoryLM())
    with pytest.raises(ValueError, match="Choose an exact decision model"):
        _run(_job(settings, "memory", _memory_rows()))
    result, _ = _run(_job(settings, "memory", _memory_rows(), kind="evaluate"))
    assert "after" not in result["scores"]


def test_the_worker_gets_no_storage_or_database_access(settings, monkeypatch):
    for name in ("FLEET_DATABASE_URL", "AWS_SECRET_ACCESS_KEY", "TYPESAFE_API_KEY"):
        monkeypatch.setenv(name, f"secret-{name}")
    settings = settings.model_copy(
        update={
            "database_url": "postgresql://fleet:db-secret@host/db",
            "llm_api_key": SecretStr("model-secret"),
            "daytona_api_key": SecretStr("sandbox-secret"),
            "tavily_api_key": SecretStr("search-secret"),
        }
    )
    agent, gate = (_job(settings, program, []) for program in ("agent", "memory"))
    assert "db-secret" not in agent.model_dump_json()
    assert "search-secret" not in agent.model_dump_json()
    assert "model-secret" in agent.model_dump_json()
    for key in ("model-secret", "sandbox-secret"):
        assert key not in gate.model_dump_json()
        assert key not in repr(agent)

    assert "TYPESAFE_API_KEY" not in optimize_runs._worker_env(agent)
    assert "TYPESAFE_API_KEY" in optimize_runs._worker_env(gate)
    for job in (agent, gate):
        assert not {"FLEET_DATABASE_URL", "AWS_SECRET_ACCESS_KEY"} & set(
            optimize_runs._worker_env(job)
        )
    gate.providers["decision_model"] = factory.RoleModelConfig(model="jev-1.14.0", api_key="own")
    assert "TYPESAFE_API_KEY" not in optimize_runs._worker_env(gate)


_CONNECT = "import json, os, signal, sys, time; job = json.load(sys.stdin); "


@pytest.fixture
def script(monkeypatch):
    """Replace the worker's module with a few lines of Python."""
    spawn, workers = asyncio.create_subprocess_exec, []

    def use(code: str) -> list[asyncio.subprocess.Process]:
        async def fake(python, *_module, **options):
            workers.append(await spawn(python, "-c", _CONNECT + code, **options))
            return workers[-1]

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake)
        return workers

    return use


@pytest.fixture
def saved(monkeypatch):
    """Keep what a run saves in memory. `running` is what the table answers."""
    state = SimpleNamespace(running=True, progress=[], outcome=None)

    async def progress(_session, _run_id, value):
        state.progress.append(value)
        return state.running

    async def finish(_session, _run_id, status, **outcome):
        state.outcome = status, outcome

    monkeypatch.setattr(db_optimize, "save_optimization_progress", progress)
    monkeypatch.setattr(db_optimize, "finish_optimization", finish)
    monkeypatch.setattr(optimize_runs, "_HEARTBEAT_SECONDS", 0.05)

    @asynccontextmanager
    async def begin():
        yield None

    state.db = SimpleNamespace(begin=begin)
    return state


async def _supervise(settings, saved, seen=None):
    job = _job(settings, "memory", [{"task": "x"}])
    watch = seen.append if seen is not None else lambda _: None
    await optimize_runs.supervise(saved.db, settings, uuid4(), job, watch)


@pytest.mark.parametrize("how", ["run", "task"])
async def test_cancelling_stops_the_worker(settings, saved, script, how, tmp_path):
    left = tmp_path / "cleaned-up"
    workers = script(
        f"signal.signal(signal.SIGTERM, lambda *_: (open({str(left)!r}, 'w'), sys.exit(130))); "
        "print(json.dumps({'progress': {'stage': 'Improving'}}), flush=True); time.sleep(60)"
    )
    seen = []
    task = asyncio.create_task(_supervise(settings, saved, seen))
    async with asyncio.timeout(10):
        while not seen:
            await asyncio.sleep(0.01)
        if how == "run":
            saved.running = False
            await task
        else:
            task.cancel()
            await asyncio.wait([task])
    assert saved.outcome == ("cancelled", {})
    assert left.exists() and workers[0].returncode == 130


async def test_a_worker_that_ignores_the_request_is_killed(settings, saved, script, monkeypatch):
    monkeypatch.setattr(optimize_runs, "_STOP_SECONDS", 0.2)
    workers = script(
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print(json.dumps({'progress': {'stage': 'Improving'}}), flush=True); time.sleep(60)"
    )
    seen = []
    task = asyncio.create_task(_supervise(settings, saved, seen))
    async with asyncio.timeout(10):
        # A signal that arrives before the worker ignores it would stop the worker.
        while not seen:
            await asyncio.sleep(0.01)
        saved.running = False
        await task
    assert workers[0].returncode == -9 and saved.outcome[0] != "completed"


async def test_the_real_worker_reports_a_bad_job(settings, saved):
    """Starts the module itself: imports, stdin, stdout and exit code."""
    async with asyncio.timeout(60):
        await _supervise(settings, saved)
    status, outcome = saved.outcome
    assert status == "failed" and "Row:1" in outcome["error"]


URL = "/api/optimize"

MODEL = "typesafe:jev-1.14.0"


@pytest.fixture
async def optimize(workspace_api, monkeypatch):
    """The routes, with a worker that reports whatever a test puts in `result`."""
    client, runtime = workspace_api
    runtime.settings.decision_model = MODEL
    runtime.decision_lm = dspy.LM(MODEL)
    runtime.optimizations, runtime.mlflow_optimization_experiment_id = set(), "7"
    page = SimpleNamespace(client=client, runtime=runtime, result={}, jobs=[], go=asyncio.Event())

    async def work(_db, _run_id, job, report):
        page.jobs.append(job)
        await page.go.wait()
        report.result = dict(page.result)
        return 0

    async def finish():
        page.go.set()
        await asyncio.gather(*runtime.optimizations)
        page.go.clear()

    async def start(**choice):
        body = {"program": "memory", "kind": "optimize", **choice}
        return await client.post(f"{URL}/runs", json=body)

    async def clear():
        async with runtime.sessionmaker.begin() as session:
            await session.execute(delete(models.OptimizationRun))
            await session.execute(delete(models.Dataset))

    monkeypatch.setattr(optimize_runs, "_work", work)
    page.start, page.finish = start, finish
    await clear()
    yield page
    await optimize_runs.stop_all(runtime.optimizations)
    await clear()


async def test_a_run_becomes_the_version_chats_use(optimize):
    page, client = optimize, optimize.client
    page.runtime.settings.mlflow_tracking_uri = "http://mlflow.test"
    empty = (await client.get(URL)).json()
    assert empty["models"]["memory"] == MODEL
    assert empty["runs"] == empty["datasets"] == empty["ignored"] == []

    started = await page.start()
    assert started.status_code == 201
    run_id = started.json()
    busy = await page.start(program="agent")
    assert busy.status_code == 409 and "Another optimization" in busy.json()["detail"]
    [running] = (await client.get(URL)).json()["runs"]
    assert (running["id"], running["status"]) == (run_id, "running")
    # It has no version yet.
    choice = {"run_id": run_id}
    assert (await client.put(f"{URL}/versions/memory", json=choice)).status_code == 409

    v2_state = {
        "version": 2,
        "decision_model": MODEL,
        "criteria_sha256": memory_criteria_sha256(),
        "fields": {},
    }
    page.result = {
        "scores": {"cases": 1, "before": 0.0, "after": 100.0},
        "cases": [{"id": "case-1", "task": "Remember", "before": 0.0, "after": 100.0}],
        "changes": [{"name": "worth_saving", "before": 0.5, "after": 0.4}],
        "state": v2_state,
        "mlflow_run_id": "abc",
    }
    await page.finish()
    report = (await client.get(f"{URL}/runs/{run_id}")).json()
    assert report["status"] == "completed" and report["scores"] == page.result["scores"]
    assert report["cases"] == page.result["cases"] and report["changes"] == page.result["changes"]
    assert report["mlflow_url"] == "http://mlflow.test/#/experiments/7/runs/abc"
    assert "state" not in report
    assert (await client.get(f"{URL}/runs/{uuid4()}")).status_code == 404

    assert (await client.put(f"{URL}/versions/skills", json=choice)).status_code == 409
    assert (await client.put(f"{URL}/versions/memory", json=choice)).status_code == 204
    in_use = (await client.get(URL)).json()
    assert in_use["runs"][0]["active"] and in_use["ignored"] == []
    # A gate version counts only with the exact model it was tuned for.
    page.runtime.decision_lm = dspy.LM("typesafe:jev-1.15.0")
    assert (await client.get(URL)).json()["ignored"] == ["memory"]

    # The next run starts from the version in use. An evaluation produces none.
    page.result = {"scores": {"cases": 1, "before": 100.0}}
    scored = (await page.start(kind="evaluate")).json()
    await page.finish()
    assert [job.state for job in page.jobs] == [None, v2_state]
    refused = await client.put(f"{URL}/versions/memory", json={"run_id": scored})
    newest, first = (await client.get(URL)).json()["runs"]
    assert refused.status_code == 409 and first["active"]
    assert (newest["id"], newest["settings"]["version"]) == (scored, run_id)

    assert (await client.put(f"{URL}/versions/memory", json={"run_id": None})).status_code == 204
    assert not any(run["active"] for run in (await client.get(URL)).json()["runs"])


async def test_cancelling_a_run(optimize):
    run_id = (await optimize.start()).json()
    cancel = f"{URL}/runs/{run_id}/cancel"
    assert (await optimize.client.post(cancel)).status_code == 204
    assert (await optimize.client.post(cancel)).status_code == 409
    await optimize.finish()  # Its process reports a result, which no longer counts.
    [run] = (await optimize.client.get(URL)).json()["runs"]
    assert run["status"] == "cancelled" and run["scores"] == {}


async def test_chats_use_the_chosen_versions(offline, monkeypatch):
    versions = {"agent": {"tuned": "agent"}, "skills": {"tuned": "skills"}, "memory": {"tuned": 1}}
    seen = {}

    async def active(_session, *programs):
        return {program: versions[program] for program in programs}

    async def select(_settings, registry, _task, pins, *, state=None, **_options):
        seen["skills"] = state
        return unavailable_skill_selection(registry, pins, MODEL)

    async def run(workspace):
        seen["agent"] = workspace.optimized_state
        await workspace.emit(workspace.run_id, tools.RunResultEvent("Done"))
        return dspy.Prediction(answer="Done", history=dspy.History(messages=[]))

    async def consolidate(*_args, state=None, **_options):
        seen["memory"] = state

    monkeypatch.setattr(db_optimize, "active_versions", active)
    monkeypatch.setattr(routing, "select_skills_async", select)
    monkeypatch.setattr(agent, "run_workspace_task", run)
    monkeypatch.setattr(memories.memory, "consolidate_memory", consolidate)
    payload = {**PAYLOAD, "pinned_skills": []}
    response = await offline.client.post(f"{offline.base}/chat", json=payload)
    assert response.status_code == 200 and "Done" in response.text
    async with asyncio.timeout(5):
        while "memory" not in seen:
            await asyncio.sleep(0.01)
    assert seen == versions


@pytest.fixture
def skill_version(settings, monkeypatch):
    """A Skill selector version that was tuned for the bundled skills."""
    registry = SkillRegistry.load(skills_registry.bundled_skills_dir())

    async def installed(_runtime):
        return registry

    monkeypatch.setattr(http_optimize, "skill_registry", installed)
    router = build_skill_selector(registry.available_skills(settings))
    return router.calibration(MODEL).model_dump()


def _with_other_criteria(version, *names):
    """The version as it is after an edit to these skills, or to all of them."""
    stale = {
        name: threshold | {"criteria_sha256": "0" * 64}
        for name, threshold in version["thresholds"].items()
        if name in names or not names
    }
    return version | {"thresholds": version["thresholds"] | stale}


async def test_ignored_handles_provider_errors_and_floating_models(
    settings, monkeypatch, skill_version
):
    runtime = SimpleNamespace(settings=settings, decision_lm=dspy.LM(MODEL))
    valid_memory = {
        "version": 2,
        "decision_model": MODEL,
        "criteria_sha256": memory_criteria_sha256(),
        "fields": {},
    }
    valid_skills = skill_version
    mismatched_skills = valid_skills | {"decision_model": "typesafe:jev-1.13.0"}
    states: dict[models.ProgramName, models.JsonObject | None] = {
        "memory": valid_memory,
        "skills": mismatched_skills,
    }

    from contextlib import asynccontextmanager

    async def resolve_model(model: str):
        @asynccontextmanager
        async def fake(_runtime, _effective):
            yield dspy.LM(model)

        monkeypatch.setattr(http_optimize, "open_decision_lm", fake)

    assert await http_optimize._ignored(runtime, settings, {}) == {}  # type: ignore[arg-type]

    await resolve_model(MODEL)
    assert (
        await http_optimize._ignored(
            runtime,
            settings,
            {"memory": valid_memory, "skills": valid_skills},  # type: ignore[arg-type]
        )
        == {}
    )
    assert await http_optimize._ignored(runtime, settings, states) == {"skills": "model_mismatch"}  # type: ignore[arg-type]

    # Legacy v1 memory, stale criteria digest, and invalid/legacy skills are ignored even when
    # decision_model matches the current model.
    legacy_memory = {"decision_model": MODEL, "gate": {"signature": {"instructions": "old"}}}
    stale_memory = valid_memory | {"criteria_sha256": "0" * 64}
    legacy_skills = {"fields": {"needs_skill": {"threshold": 0.9}}}
    v1_skills = valid_skills | {"version": 1}
    stale_skills = _with_other_criteria(valid_skills)
    for bad_states in (
        {"memory": legacy_memory, "skills": valid_skills},
        {"memory": stale_memory, "skills": valid_skills},
    ):
        assert await http_optimize._ignored(runtime, settings, bad_states) == {
            "memory": "invalid_calibration"
        }  # type: ignore[arg-type]
    for bad_skills in (legacy_skills, v1_skills, stale_skills, None):
        assert await http_optimize._ignored(
            runtime,
            settings,
            {"memory": valid_memory, "skills": bad_skills},  # type: ignore[arg-type]
        ) == {"skills": "invalid_calibration"}
    # One edited skill goes back to its default. Chats still use the rest of the version.
    one_edited = _with_other_criteria(valid_skills, "web-research", "data-analysis")
    assert await http_optimize._ignored(runtime, settings, {"skills": one_edited}) == {}  # type: ignore[arg-type]

    # Floating decision models ignore every tuned gate, even when names match.
    for floating in ("typesafe:jev-latest", "typesafe/jev-preview"):
        await resolve_model(floating)
        floating_states: dict[models.ProgramName, models.JsonObject | None] = {
            "memory": valid_memory | {"decision_model": floating},
            "skills": valid_skills | {"decision_model": floating},
        }
        assert await http_optimize._ignored(runtime, settings, floating_states) == {  # type: ignore[arg-type]
            "memory": "model_unavailable",
            "skills": "model_unavailable",
        }

    # Deleted providers, blocked endpoints, decrypt failures, and HTTP errors never 500.
    for error in (
        ValueError("Selected provider or model is unavailable"),
        catalog.EndpointValidationError("Blocked endpoint"),
        credentials.CredentialEncryptionError("Cannot decrypt key"),
        HTTPException(409, "Provider missing"),
    ):

        @asynccontextmanager
        async def fail(_runtime, _effective, err=error):
            raise err
            yield  # pragma: no cover

        monkeypatch.setattr(http_optimize, "open_decision_lm", fail)
        assert await http_optimize._ignored(runtime, settings, states) == {  # type: ignore[arg-type]
            "memory": "model_unavailable",
            "skills": "model_unavailable",
        }


async def test_memory_gate_updates_pending_in_place_without_touching_approved_or_global(
    settings, monkeypatch
):
    seen_statuses: list[list[str]] = []

    async def predict(self, **kwargs):
        if self.signature is DistillMemory:
            target_id = kwargs["existing_memories"][0]["id"]
            return SimpleNamespace(content="Refined memory fact.", supersedes_id=target_id)
        seen_statuses.append([item["status"] for item in kwargs["existing_memories"]])
        return SimpleNamespace(
            worth_saving=SimpleNamespace(value=True, probability=0.95),
            action=SimpleNamespace(value="update"),
        )

    monkeypatch.setattr(dspy.Predict, "aforward", predict)
    pending_candidate = await consolidate_memory(
        settings,
        "remember it",
        "Remembered.",
        [{"id": "pending-1", "content": "Old pending.", "scope": "project", "approved": False}],
        decision_lm=dspy.LM("typesafe:jev-latest"),
    )
    assert pending_candidate.action == "update"
    assert pending_candidate.supersedes_id == "pending-1"
    assert pending_candidate.approved is True

    # Global facts are read-only deduplication context and can never be superseded.
    global_candidate = await consolidate_memory(
        settings,
        "remember it",
        "Remembered.",
        [{"id": "global-1", "content": "Global rule.", "scope": "global", "approved": True}],
        decision_lm=dspy.LM("typesafe:jev-latest"),
    )
    assert global_candidate.action == "insert"
    assert global_candidate.supersedes_id is None
    assert global_candidate.approved is True
    assert seen_statuses == [["pending"], ["approved"]]


def test_memory_calibration_v2_validation_and_fallbacks():
    tuned = dspy.Predict(MemoryGate)
    tuned.fields = {
        "worth_saving": {"threshold": 0.35},
        "action": {"weights": {"insert": 1.2, "update": 0.8, "skip": 1.0}},
    }
    calibration = memory_calibration(tuned, EXACT_MODEL)
    assert calibration.version == 2
    assert calibration.dspy_version == version("dspy")
    assert calibration.criteria_sha256 == memory_criteria_sha256()

    dumped = calibration.model_dump(mode="json")
    restored = memory_gate(dumped, EXACT_MODEL)
    assert restored.fields == tuned.fields
    assert restored.signature.instructions == MemoryGate.instructions

    # Legacy v1 state (including stale instructions) silently falls back without altering signature.
    legacy_gate_state = tuned.dump_state()
    legacy_gate_state["signature"]["instructions"] = "Stale instructions from v1."
    legacy_v1 = {"decision_model": EXACT_MODEL, "gate": legacy_gate_state}
    fallback = memory_gate(legacy_v1, EXACT_MODEL)
    assert fallback.fields == {}
    assert fallback.signature.instructions == MemoryGate.instructions

    # Wrong model, blank/None model, floating model, or stale criteria digest all fall back.
    for model in ("typesafe:jev-1.15.0", f"  {EXACT_MODEL}  ", "", None):
        assert memory_gate(dumped, model).fields == {}
    for floating in ("typesafe:jev-latest", "typesafe/jev-preview"):
        floating_state = dumped | {"decision_model": floating}
        assert memory_gate(floating_state, floating).fields == {}
    stale_digest = dumped | {"criteria_sha256": "0" * 64}
    assert memory_gate(stale_digest, EXACT_MODEL).fields == {}

    # Tampered field overrides (including instructions/criteria injection) fail validation.
    for bad_fields in (
        {"worth_saving": {"threshold": 0.6, "instructions": "Injected"}},
        {"worth_saving": {"threshold": 0.6, "criteria": {"true": "Injected"}}},
        {"worth_saving": {"threshold": 1.5}},
        {"worth_saving": {"threshold": True}},
        {"action": {"weights": {"insert": 0.0, "update": 0.0, "skip": 0.0}}},
        {"action": {"weights": {"unknown": 1.0}}},
        {"unknown_field": {"threshold": 0.5}},
    ):
        tampered = dumped | {"fields": bad_fields}
        with pytest.raises(ValidationError):
            MemoryCalibration.model_validate(tampered)
        assert memory_gate(tampered, EXACT_MODEL).fields == {}


@pytest.mark.parametrize(
    "decision",
    [
        SimpleNamespace(
            worth_saving=SimpleNamespace(value="yes", probability=0.8),
            action=SimpleNamespace(value="insert"),
        ),
        SimpleNamespace(
            worth_saving=SimpleNamespace(value=True, probability=-0.1),
            action=SimpleNamespace(value="insert"),
        ),
        SimpleNamespace(
            worth_saving=SimpleNamespace(value=True, probability=1.1),
            action=SimpleNamespace(value="insert"),
        ),
        SimpleNamespace(
            worth_saving=SimpleNamespace(value=True, probability=float("nan")),
            action=SimpleNamespace(value="insert"),
        ),
        SimpleNamespace(
            worth_saving=SimpleNamespace(value=True, probability=True),
            action=SimpleNamespace(value="insert"),
        ),
        SimpleNamespace(
            worth_saving=SimpleNamespace(value=True, probability=0.8),
            action=SimpleNamespace(value="delete"),
        ),
    ],
)
async def test_consolidate_memory_rejects_invalid_decision_evidence(
    settings, monkeypatch, decision
):
    async def predict(self, **kwargs):
        return decision

    monkeypatch.setattr(dspy.Predict, "aforward", predict)
    with pytest.raises(ValueError, match="Invalid memory gate decision"):
        await consolidate_memory(settings, "task", "answer", [], decision_lm=dspy.LM(EXACT_MODEL))


async def test_memory_approval_stays_independent_of_reanchor_threshold(settings, monkeypatch):
    tuned = dspy.Predict(MemoryGate)
    tuned.fields = {"worth_saving": {"threshold": 0.40}}
    state = memory_calibration(tuned, EXACT_MODEL).model_dump(mode="json")
    probabilities = iter([0.80, 0.90])

    async def predict(self, **kwargs):
        if self.signature is DistillMemory:
            return SimpleNamespace(content="Remember EUR currency.", supersedes_id=None)
        assert self.fields["worth_saving"]["threshold"] == 0.40
        return SimpleNamespace(
            worth_saving=SimpleNamespace(value=True, probability=next(probabilities)),
            action=SimpleNamespace(value="insert"),
        )

    monkeypatch.setattr(dspy.Predict, "aforward", predict)
    below = await consolidate_memory(
        settings,
        "remember",
        "done",
        [],
        sub_lm=dspy.LM("openai/sub"),
        decision_lm=dspy.LM(EXACT_MODEL),
        state=state,
    )
    at_threshold = await consolidate_memory(
        settings,
        "remember",
        "done",
        [],
        sub_lm=dspy.LM("openai/sub"),
        decision_lm=dspy.LM(EXACT_MODEL),
        state=state,
    )
    assert below.action == "insert" and below.approved is False
    assert at_threshold.action == "insert" and at_threshold.approved is True


def test_worker_tracked_records_redacted_traces_and_keeps_active_callback(
    settings, trace_uri, monkeypatch
):
    import importlib
    from concurrent.futures import ThreadPoolExecutor

    import mlflow
    from mlflow.dspy.callback import MlflowCallback

    from fleet_rlm import tracing

    mlflow_dspy_autolog = importlib.import_module("mlflow.dspy.autolog")
    env_canary = "sk-worker-env-canary-9876543210"
    provider_canary = "opaque-worker-provider-secret-1234567890"
    media_canary = "Z" * 128
    experiment_name = f"worker-trace-{uuid4().hex[:8]}"
    tracked_settings = settings.model_copy(
        update={
            "mlflow_tracking_uri": trace_uri,
            "mlflow_experiment": experiment_name,
            "llm_api_key": SecretStr(env_canary),
        }
    )
    job = _job(tracked_settings, "memory", [])
    job.providers["decision_model"] = factory.RoleModelConfig(
        model="jev-1.14.0", dialect="typesafe", api_key=provider_canary
    )

    class EchoLM(DummyLM):
        def __init__(self):
            super().__init__([], follow_examples=True)

        def _use_example(self, _messages):
            answer = f"ok {env_canary} {provider_canary} data:image/png;base64,{media_canary}"
            return self._format_answer_fields({"answer": answer})

    program = dspy.Predict("question -> answer")
    devset = [
        dspy.Example(
            question=f"q-{i} {env_canary} {provider_canary}",
            answer="ok",
        ).with_inputs("question")
        for i in range(4)
    ]

    with (
        dspy.context(track_usage=dspy.settings.track_usage),
        worker._tracked(tracked_settings, job) as run_id,
    ):
        assert run_id is not None
        active_cb = mlflow_dspy_autolog._active_callback()
        assert isinstance(active_cb, tracing.FleetMlflowCallback)
        # Worker threads without ContextVar propagation still inherit bounded capture & secrets
        # and MUST see FleetMlflowCallback (never an un-redacted stock MlflowCallback).
        with ThreadPoolExecutor(max_workers=1) as pool:
            thread_bounded = pool.submit(tracing.bounded_capture).result()
            thread_payload = pool.submit(
                tracing.payload, {"secret": provider_canary, "env": env_canary}
            ).result()
            thread_callbacks = pool.submit(lambda: list(dspy.settings.callbacks)).result()
            plain_lm = EchoLM()
            plain_pred = pool.submit(
                lambda: dspy.Predict("question -> answer")(
                    question=f"plain-thread {env_canary} {provider_canary}", lm=plain_lm
                )
            ).result()
        assert plain_pred.answer.startswith("ok ")
        assert thread_bounded is True
        assert provider_canary not in json.dumps(thread_payload)
        assert env_canary not in json.dumps(thread_payload)
        assert not any(type(cb) is MlflowCallback for cb in thread_callbacks)
        assert any(isinstance(cb, tracing.FleetMlflowCallback) for cb in thread_callbacks)
        with dspy.context(lm=EchoLM()):
            result = dspy.Evaluate(
                devset=devset,
                metric=lambda _ex, _pred, _trace=None: 1.0,
                num_threads=4,
            )(program)
            assert result.score == 100.0

        # Nested without_tracing(process_wide=True) suppresses plain-thread callbacks and restores
        # FleetMlflowCallback cleanly on exit.
        with tracing.without_tracing(process_wide=True):
            with ThreadPoolExecutor(max_workers=1) as pool:
                suppressed_callbacks = pool.submit(lambda: list(dspy.settings.callbacks)).result()
            assert not any(isinstance(cb, MlflowCallback) for cb in suppressed_callbacks)
        with ThreadPoolExecutor(max_workers=1) as pool:
            restored_callbacks = pool.submit(lambda: list(dspy.settings.callbacks)).result()
        assert any(isinstance(cb, tracing.FleetMlflowCallback) for cb in restored_callbacks)

    assert not any(isinstance(cb, MlflowCallback) for cb in dspy.settings.callbacks)
    with ThreadPoolExecutor(max_workers=1) as pool:
        post_thread_callbacks = pool.submit(lambda: list(dspy.settings.callbacks)).result()
    assert not any(isinstance(cb, MlflowCallback) for cb in post_thread_callbacks)
    experiment = mlflow.MlflowClient(tracking_uri=trace_uri).get_experiment_by_name(experiment_name)
    assert experiment is not None
    traces = mlflow.search_traces(
        locations=[experiment.experiment_id],
        return_type="list",
    )
    assert len(traces) >= 5
    serialized = "\n".join(trace.to_json() for trace in traces)
    assert env_canary not in serialized
    assert provider_canary not in serialized
    assert media_canary not in serialized

    # Partial autolog failure after installing stock MlflowCallback must not leave it globally,
    # even if mlflow.dspy.autolog(disable=True) also raises.
    def partial_autolog(**kwargs):
        if not kwargs.get("disable"):
            dspy.configure(callbacks=[*dspy.settings.callbacks, MlflowCallback()])
            raise RuntimeError("safe_patch failed")
        raise RuntimeError("disable also failed")

    with monkeypatch.context() as patch:
        patch.setattr(mlflow.dspy, "autolog", partial_autolog)
        with worker._tracked(tracked_settings, job) as partial_run_id:
            assert partial_run_id is None
            with ThreadPoolExecutor(max_workers=1) as pool:
                after_partial = pool.submit(lambda: list(dspy.settings.callbacks)).result()
            assert not any(isinstance(cb, MlflowCallback) for cb in after_partial)

    # Failed start_run must not leave autolog armed and must suppress spans on worker threads.
    autolog_calls: list[dict[str, object]] = []
    monkeypatch.setattr(mlflow.dspy, "autolog", lambda **kwargs: autolog_calls.append(kwargs))
    monkeypatch.setattr(
        mlflow, "start_run", lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("mlflow down"))
    )
    with worker._tracked(tracked_settings, job) as failed_run_id:
        assert failed_run_id is None
        assert autolog_calls == []
        with ThreadPoolExecutor(max_workers=1) as pool:

            def start_root_span_in_thread() -> object:
                with tracing.span("fleet.rlm.run", root=True) as root_span:
                    return root_span

            assert pool.submit(start_root_span_in_thread).result() is None


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    for name, desc in (
        ("data-analysis", "Analyze tabular CSV data"),
        ("charts", "Render matplotlib visualizations"),
    ):
        skill_dir = skills_dir / name
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {desc}\n---\nUse {name}.\n",
            encoding="utf-8",
        )
    return Settings(
        _env_file=None,
        database_url=(
            "postgresql+psycopg://user:password@ep-prod-pooler.region.aws.neon.tech/fleet"
            "?sslmode=require"
        ),
        database_direct_url=(
            "postgresql+psycopg://user:password@ep-prod.region.aws.neon.tech/fleet?sslmode=require"
        ),
        daytona_api_key="offline",
        daytona_image="offline",
        llm_model="openai/gpt-4o-mini",
        sub_llm_model="openai/gpt-4o-mini",
        llm_api_key="offline",
        mlflow_tracking_uri=None,
        skills_dir=skills_dir,
    )
