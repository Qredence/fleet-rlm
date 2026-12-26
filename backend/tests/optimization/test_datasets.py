"""Dataset rows, how they are split, and what the gates read from them."""

import json
from types import SimpleNamespace as Case

import dspy
import pytest
from pydantic import SecretStr, ValidationError

from fleet_rlm import datasets, evals, skills
from fleet_rlm.optimize import programs
from fleet_rlm.resources import BACKEND_ROOT


def _tasks(parts):
    return [[case.task for case in part] for part in parts]


def test_cases_are_shared_out_the_same_way_every_time():
    cases = [Case(task=index) for index in range(10)]
    parts = _tasks(datasets.split_cases("agent", cases))
    assert [len(part) for part in parts] == [6, 2, 2]
    assert sorted(sum(parts, [])) == list(range(10))
    assert _tasks(datasets.split_cases("agent", cases)) == parts
    assert [len(part) for part in datasets.split_cases("memory", cases)] == [7, 3]
    assert [len(part) for part in datasets.split_cases("agent", cases[:3])] == [1, 1, 1]
    with pytest.raises(ValueError, match="Nothing is left for holdout"):
        datasets.split_cases("agent", cases[:2])


def test_a_lineage_stays_together_and_kinds_are_spread():
    cases = [Case(task=(kind, n), lineage=f"{kind}{n // 2}") for kind in "ab" for n in range(20)]
    train, held_out = datasets.split_cases("skills", cases, kind=lambda case: case.task[0])
    assert {case.lineage for case in train}.isdisjoint(case.lineage for case in held_out)
    assert [sum(case.task[0] == kind for case in held_out) for kind in "ab"] == [6, 6]
    with pytest.raises(ValueError, match="Nothing is left for val, holdout"):
        datasets.split_cases("agent", [Case(task=n, lineage="same") for n in range(5)])


def test_declared_splits_are_kept():
    cases = [Case(task=n, split=split) for n, split in enumerate(("holdout", "val", "train"))]
    assert _tasks(datasets.split_cases("agent", cases)) == [[2], [1], [0]]
    assert _tasks(datasets.split_cases("skills", cases)) == [[2], [0, 1]]  # A gate has no val part.
    with pytest.raises(ValueError, match="Either all rows or no rows"):
        datasets.split_cases("skills", [*cases, Case(task=3)])
    shared = [Case(task=n, lineage="x", split=split) for n, split in enumerate(("train", "val"))]
    with pytest.raises(ValueError, match="'x' appears in more than one split"):
        datasets.split_cases("agent", shared)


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
    with pytest.raises(datasets.DatasetValidationError, match=error):
        datasets.read_dataset(raw, "memory")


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
)
def test_an_upload_with_a_secret_is_refused(secret):
    raw = json.dumps({"task": secret, "answer": "", "worth_saving": False}).encode()
    with pytest.raises(datasets.DatasetValidationError, match="credentials or API keys") as error:
        datasets.read_dataset(raw, "memory")
    assert secret not in str(error.value)


def test_an_agent_upload_needs_a_verifier_that_works():
    row = {"task": "Count", "verifier": {"type": "exact", "expected": "3"}}
    raw = "\n".join([json.dumps(row)] * 3).encode()
    assert datasets.read_dataset(raw, "agent") == [row] * 3
    broken = json.dumps(row | {"verifier": {"type": "unknown"}}).encode()
    with pytest.raises(datasets.DatasetValidationError, match="Line 1: verifier"):
        datasets.read_dataset(broken, "agent")


def test_skill_rows_read_like_chat(settings):
    settings = settings.model_copy(update={"skills_dir": BACKEND_ROOT / "skills"})
    registry = skills.SkillRegistry.load(settings.skills_dir)
    turns = [{"user": "Look up the 2024 results.", "assistant": "Found national totals."}]
    rows = [
        {
            "task": "who won in Georgia?",
            "prior_turns": turns,
            "expected_skill": "web-research",
            "secondary_skills": ["data-analysis"],
            "lineage": "election",
            "split": "train",
        },
        {"task": "hello there", "project": True, "expected_skill": None, "split": "holdout"},
    ]
    with pytest.raises(ValueError, match="TAVILY_API_KEY"):
        programs.skill_examples(rows, registry, settings)
    settings = settings.model_copy(update={"tavily_api_key": SecretStr("offline-tavily")})
    first, second = programs.skill_examples(rows, registry, settings)
    assert first.task == skills.format_selector_task("who won in Georgia?", turns)
    assert first.expected_skills == ["web-research", "data-analysis"]
    assert (first.lineage, first.split) == ("election", "train")
    assert second.task == skills.format_selector_task("hello there", project=True)
    assert second.needs_skill is False


def test_a_skill_row_names_one_primary_skill():
    catalog = {"table": ("table", None), "web-research": ("web-research", "disabled")}
    row = {
        "task": "Read",
        "expected_skill": " @table ",
        "forbidden_skills": [" @web-research "],
    }
    labels = datasets.SkillRow.model_validate(row).labels(catalog, location="Line 1")
    assert labels == ("table", [], [], ["web-research"])
    row["expected_skill"] = ["table"]
    with pytest.raises(ValidationError, match="must be a nonempty string"):
        datasets.SkillRow.model_validate(row)


def test_memory_rows_read_like_chat():
    usd = "Approved global memory: Default currency is USD."
    existing = [
        {"id": "m1", "content": usd, "scope": "global", "approved": True},
        {"content": "Pending session memory: Draft batch size 32.", "approved": False},
        {"id": "m3", "content": "Explicit status.", "scope": "session", "status": "pending"},
        {"id": "m4", "content": "Chat shows three.", "scope": "global", "approved": True},
    ]
    row = {
        "task": "Use EUR.",
        "answer": "Done.",
        "worth_saving": True,
        "existing_memories": existing,
    }
    (example,) = programs.memory_examples([row])
    assert (example.action, example.scope) == ("insert", "session")
    assert example.existing_memories == [
        {
            "id": "m1",
            "content": "Default currency is USD.",
            "scope": "global",
            "status": "approved",
        },
        {"id": "mem-2", "content": "Draft batch size 32.", "scope": "session", "status": "pending"},
        {"id": "m3", "content": "Explicit status.", "scope": "session", "status": "pending"},
    ]


@pytest.mark.parametrize(
    ("verifier", "field"),
    [
        ({"type": "artifact"}, "artifacts"),
        ({"type": "artifact", "artifacts": None}, "artifacts"),
        ({"type": "artifact", "artifacts": {}, "answer_verifier": {"type": "exact"}}, "artifacts"),
        ({"type": "artifact", "artifcats": {"report.md": True}}, "artifcats"),
        ({"type": "fact_checklist", "required_paterns": ["right"]}, "required_paterns"),
        (
            {"type": "artifact", "artifacts": {"report.md": {"text_contans": ["right"]}}},
            "artifacts.report.md.text_contans",
        ),
        (
            {
                "type": "artifact",
                "artifacts": {"report.md": True},
                "answer_verifier": {"type": "exact", "expected": "right", "typo": 1},
            },
            "answer_verifier.typo",
        ),
    ],
)
def test_bad_verifier_names_the_line_and_field(verifier, field, settings):
    good = {"task": "Count", "answer": "right"}
    bad = good | {"verifier": verifier}
    raw = f"{json.dumps(good)}\n\n{json.dumps(bad)}\n{json.dumps(good)}".encode()
    with pytest.raises(datasets.DatasetValidationError) as error:
        datasets.read_dataset(raw, "agent")
    assert str(error.value).startswith(f"Line 3: verifier.{field}:")
    # A dataset that was saved before uploads refused this still runs, and the case names it.
    examples, _ = programs.agent_cases([good, bad], skills.SkillRegistry.load(settings.skills_dir))
    assert examples[0].refused_check is None
    assert examples[1].refused_check.startswith(f"Row:2: verifier.{field}:")


@pytest.mark.parametrize(
    ("verifier", "scores"),
    [
        ({"type": "exact", "expected": "right", "typo": 1}, [1, 0, 1]),
        ({"type": "artifact", "artifacts": {"report.md": "yes"}}, [1, 1, 0]),
        ({"type": "artifact", "artifacts": {"report.md": None}}, [1, 1, 0]),
        ({"type": "artifact", "artifacts": {"report.md": {"min_size": 50}}}, [1, 1, 0]),
        ({"type": "artifact", "artifacts": {"report.md": {"text_contans": ["no"]}}}, [1, 1, 0]),
        (
            {"type": "artifact", "artifacts": {"report.md": {"png_nonblank": None, "min_size": 5}}},
            [1, 1, 0],
        ),
        (
            {
                "type": "artifact",
                "artifacts": {"report.md": {"png_nonblank": "false", "text_contains": ["text"]}},
            },
            [0, 0, 0],
        ),
        ({"type": "artifact"}, [1, 1, 1]),
        (
            {
                "type": "artifact",
                "artifacts": {},
                "answer_verifier": {"type": "exact", "expected": "right"},
            },
            [1, 0, 1],
        ),
        ({"type": "fact_checklist", "required_patterns": None, "max_words": 1}, [1, 0, 1]),
        ({"type": "fact_checklist", "required_patterns": ["right", ""]}, [1, 0.5, 1]),
        ({"type": "fact_checklist", "required_patterns": ["right", [None]]}, [0.5, 0, 0.5]),
    ],
)
def test_a_saved_case_keeps_the_score_it_had(verifier, scores, settings):
    """Fleet 0.17.0 saved these checks and gave these scores. An upload may no longer have them."""
    with pytest.raises(ValidationError):
        datasets.parse_verifier(verifier)
    registry = skills.SkillRegistry.load(settings.skills_dir)
    (example,), _ = programs.agent_cases([{"task": "Count", "verifier": verifier}], registry)
    files = {"report.md": b"text"}
    answers = [("right", files), ("wrong answer", files), ("right", {})]
    assert [
        evals.rlm_metric(example, dspy.Prediction(answer=answer, artifacts=artifacts)).score
        for answer, artifacts in answers
    ] == scores


def test_a_saved_case_that_never_worked_still_stops_the_run(settings):
    registry = skills.SkillRegistry.load(settings.skills_dir)
    check = {"type": "artifact", "artifacts": {"report.md": {"text_contains": "right"}}}
    with pytest.raises(
        datasets.DatasetValidationError, match=r"^Row:1: verifier\.artifacts\.report\.md\.text_co"
    ):
        programs.agent_cases([{"task": "Count", "verifier": check | {"typo": 1}}], registry)


def test_null_is_an_empty_list_in_an_optional_check(settings):
    def rows(empty):
        checklist = {
            "type": "fact_checklist",
            "required_patterns": ["EUR"],
            "forbidden_patterns": empty,
        }
        files = {
            "chart.svg": {"svg_labels": empty, "text_contains": empty, "text_excludes": ["x"]},
            "notes.md": {"text_contains": ["x"], "text_excludes": empty},
            "SKILL.md": {"skill_md": {"required_tokens": empty, "forbidden_tokens": empty}},
        }
        verifiers = (checklist, {"type": "artifact", "artifacts": files}, {"type": "exact"})
        return [{"task": "Count", "verifier": verifier} for verifier in verifiers]

    def parsed(empty):
        return [datasets.parse_verifier(row["verifier"]) for row in rows(empty)]

    assert parsed(None) == parsed([])
    upload = "\n".join(map(json.dumps, rows(None))).encode()
    saved = datasets.read_dataset(upload, "agent")
    examples, _ = programs.agent_cases(saved, skills.SkillRegistry.load(settings.skills_dir))
    assert [example.refused_check for example in examples] == [None] * 3


def test_artifact_check_round_trips_serialization():
    # Existence-only checks serialize to {} and round-trip through model_dump/model_dump_json.
    empty = datasets.ArtifactCheck()
    assert empty.model_dump() == {}
    assert datasets.ArtifactCheck.model_validate(empty.model_dump()) == empty
    assert datasets.ArtifactCheck.model_validate_json(empty.model_dump_json()) == empty

    for raw_check in (True, {}):
        verifier = datasets.parse_verifier(
            {"type": "artifact", "artifacts": {"out.txt": raw_check}}
        )
        assert isinstance(verifier, datasets.ArtifactVerifier)
        dumped = verifier.model_dump()
        dumped_json = json.loads(verifier.model_dump_json())
        assert dumped["artifacts"]["out.txt"] == {}
        assert dumped_json["artifacts"]["out.txt"] == {}
        assert datasets.parse_verifier(dumped) == verifier
        assert datasets.parse_verifier(dumped_json) == verifier
        assert datasets.RlmRow.model_validate({"task": "x", "verifier": dumped}).verifier == dumped
        assert (
            datasets.RlmRow.model_validate({"task": "x", "verifier": dumped_json}).verifier
            == dumped_json
        )

    # Content-checked ArtifactChecks still dump their full fields and round-trip cleanly.
    for raw_check in (
        {"png_nonblank": True, "min_size": 50},
        {"json_equals": False},
        {"text_contains": ["ok"]},
    ):
        verifier = datasets.parse_verifier(
            {"type": "artifact", "artifacts": {"out.bin": raw_check}}
        )
        assert isinstance(verifier, datasets.ArtifactVerifier)
        dumped = verifier.model_dump()
        dumped_json = json.loads(verifier.model_dump_json())
        assert set(dumped["artifacts"]["out.bin"]) == set(datasets.ArtifactCheck.model_fields)
        assert datasets.parse_verifier(dumped) == verifier
        assert datasets.parse_verifier(dumped_json) == verifier
        assert datasets.RlmRow.model_validate({"task": "x", "verifier": dumped}).verifier == dumped

    # Option-only dicts and invalid shorthands remain rejected.
    for bad_check in (
        {"min_size": 50},
        {"abs_tol": 0.1},
        {"png_nonblank": False},
        {"text_contains": []},
        {"text_contains": None},
        {"json_equals": None},
        False,
        None,
        1,
    ):
        with pytest.raises(ValidationError):
            datasets.parse_verifier({"type": "artifact", "artifacts": {"out.txt": bad_check}})


def test_shipped_agent_cases_reject_a_wrong_answer():
    from fleet_rlm import optimize_runs

    examples, cases = programs.agent_cases(
        optimize_runs.builtin_rows("agent"), skills.SkillRegistry.load(BACKEND_ROOT / "skills")
    )
    assert len(examples) == len(cases) == 34
    example = next(case for case in examples if case.case_id == "web-truncated-triage")
    result = evals.rlm_metric(example, dspy.Prediction(answer="deliberately wrong"))
    assert result.score == 0 and not result.outcome.passed
