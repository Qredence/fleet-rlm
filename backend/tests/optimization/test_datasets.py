"""Dataset rows, splits, fixtures and examples from past runs."""

import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import dspy
import pytest
from pydantic import SecretStr, ValidationError
from support.optimizer import BRANCH_URL, FakeSkillLM, run_optimizer, worker_run, write_jsonl

from fleet_rlm import datasets, db, optimize, skills
from fleet_rlm.config import Settings
from fleet_rlm.resources import BACKEND_ROOT


def test_split_train_val_holdout_properties_and_validation() -> None:
    examples = [
        dspy.Example(task=f"Task {index}", answer=f"Ans {index}").with_inputs("task")
        for index in range(10)
    ]

    train_a, val_a, holdout_a = datasets.split_train_val_holdout(examples, seed=42)
    train_b, val_b, holdout_b = datasets.split_train_val_holdout(examples, seed=42)
    assert (len(train_a), len(val_a), len(holdout_a)) == (6, 2, 2)
    assert [ex.task for ex in train_a] == [ex.task for ex in train_b]
    assert [ex.task for ex in val_a] == [ex.task for ex in val_b]
    assert [ex.task for ex in holdout_a] == [ex.task for ex in holdout_b]

    train_tasks = {ex.task for ex in train_a}
    val_tasks = {ex.task for ex in val_a}
    holdout_tasks = {ex.task for ex in holdout_a}
    assert train_tasks.isdisjoint(val_tasks)
    assert train_tasks.isdisjoint(holdout_tasks)
    assert val_tasks.isdisjoint(holdout_tasks)
    assert train_tasks | val_tasks | holdout_tasks == {ex.task for ex in examples}

    # Minimum dataset size of 3 always yields three non-empty disjoint partitions.
    for ratios in ((0.6, 0.2), (0.9, 0.05), (0.05, 0.9)):
        tr, va, ho = datasets.split_train_val_holdout(
            examples[:3], train_ratio=ratios[0], val_ratio=ratios[1], seed=0
        )
        assert (len(tr), len(va), len(ho)) == (1, 1, 1)
        assert len({tr[0].task, va[0].task, ho[0].task}) == 3

    for bad_len in (0, 1, 2):
        with pytest.raises(ValueError, match="At least 3 examples"):
            datasets.split_train_val_holdout(examples[:bad_len])

    for bad_train, bad_val in (
        (0.0, 0.2),
        (-0.1, 0.2),
        (0.6, 0.0),
        (0.6, -0.1),
        (0.6, 0.4),
        (0.7, 0.3),
        (0.8, 0.3),
        (1.0, 0.1),
    ):
        with pytest.raises(ValueError, match="must be positive and sum to strictly less than 1"):
            datasets.split_train_val_holdout(examples, train_ratio=bad_train, val_ratio=bad_val)
    for bad_train, bad_val in ((float("nan"), 0.2), (0.6, float("inf"))):
        with pytest.raises(ValueError, match="must be finite numbers"):
            datasets.split_train_val_holdout(examples, train_ratio=bad_train, val_ratio=bad_val)


def test_seeded_split_order_with_uneven_lineages_and_singleton_strata() -> None:
    examples = [
        dspy.Example(task=str(index), lineage=lineage, bucket=bucket)
        for index, (lineage, bucket) in enumerate(
            [
                ("one", "a"),
                ("two", "a"),
                ("one", "a"),
                ("three", "a"),
                ("four", "b"),
                ("five", "c"),
                (None, "d"),
                ("five", "c"),
                (None, "a"),
            ]
        )
    ]
    train, holdout = datasets.split_examples(examples, seed=7)
    assert [ex.task for ex in train] == list("685702")
    assert [ex.task for ex in holdout] == list("413")
    train, holdout = datasets.split_examples(examples, seed=7, stratify_key=lambda ex: ex.bucket)
    assert [ex.task for ex in train] == list("810257")
    assert [ex.task for ex in holdout] == list("346")
    parts = datasets.split_train_val_holdout(examples, seed=7)
    assert [[ex.task for ex in part] for part in parts] == [list("60213"), list("84"), list("57")]


def test_lineage_disjoint_and_explicit_splits(tmp_path: Path, settings: Settings) -> None:
    # 1. Explicit splits preserve frozen disjoint partitions.
    explicit_2way = [
        dspy.Example(task=f"t{i}", lineage=f"lin-{i // 2}", split="train" if i < 4 else "holdout")
        for i in range(6)
    ]
    train2, holdout2 = datasets.split_examples(explicit_2way, seed=99)
    assert [ex.task for ex in train2] == ["t0", "t1", "t2", "t3"]
    assert [ex.task for ex in holdout2] == ["t4", "t5"]

    explicit_3way = [
        dspy.Example(
            task=f"r{i}",
            answer=f"a{i}",
            lineage=f"fam-{i}",
            split=("train" if i < 3 else "val" if i < 5 else "holdout"),
        )
        for i in range(7)
    ]
    tr3, va3, ho3 = datasets.split_train_val_holdout(explicit_3way, seed=123)
    assert [ex.task for ex in tr3] == ["r0", "r1", "r2"]
    assert [ex.task for ex in va3] == ["r3", "r4"]
    assert [ex.task for ex in ho3] == ["r5", "r6"]

    # Partial explicit splits are rejected.
    with pytest.raises(ValueError, match="Either all examples or no examples"):
        datasets.split_examples(
            [dspy.Example(task="a", split="train"), dspy.Example(task="b", split=None)]
        )

    # Lineage leaking across explicit splits is rejected.
    with pytest.raises(ValueError, match="leaks across multiple dataset splits"):
        datasets.split_examples(
            [
                dspy.Example(task="a", lineage="shared", split="train"),
                dspy.Example(task="b", lineage="shared", split="holdout"),
            ]
        )

    # 2. Auto lineage-grouped 2-way and 3-way splits guarantee zero lineage overlap.
    lineage_examples = [
        dspy.Example(task=f"ex-{fam}-{idx}", answer="ok", lineage=f"fam-{fam}")
        for fam in range(6)
        for idx in range(3)
    ]
    tr_lin, ho_lin = datasets.split_examples(lineage_examples, train_ratio=0.7, seed=7)
    assert {ex.lineage for ex in tr_lin}.isdisjoint({ex.lineage for ex in ho_lin})
    assert len(tr_lin) + len(ho_lin) == len(lineage_examples)

    tr_l3, va_l3, ho_l3 = datasets.split_train_val_holdout(
        lineage_examples, train_ratio=0.5, val_ratio=0.25, seed=7
    )
    sets3 = [{ex.lineage for ex in part} for part in (tr_l3, va_l3, ho_l3)]
    assert sets3[0].isdisjoint(sets3[1])
    assert sets3[0].isdisjoint(sets3[2])
    assert sets3[1].isdisjoint(sets3[2])
    assert len(tr_l3) + len(va_l3) + len(ho_l3) == len(lineage_examples)

    # Fewer distinct lineages than required splits raises ValueError.
    with pytest.raises(ValueError, match="At least 3 distinct lineages"):
        datasets.split_train_val_holdout(
            [
                dspy.Example(task="a", answer="1", lineage="only-a"),
                dspy.Example(task="b", answer="2", lineage="only-a"),
                dspy.Example(task="c", answer="3", lineage="only-b"),
            ]
        )


def test_skills_dataset_multiturn_secondary_and_unavailable_guard(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prod_skills_dir = BACKEND_ROOT / "skills"
    no_tavily_settings = settings.model_copy(
        update={"skills_dir": prod_skills_dir, "tavily_api_key": None}
    )
    with_tavily_settings = settings.model_copy(
        update={"skills_dir": prod_skills_dir, "tavily_api_key": SecretStr("offline-tavily")}
    )

    dataset = write_jsonl(
        tmp_path / "skills_web.jsonl",
        [
            {
                "task": "who won in Georgia?",
                "prior_turns": [
                    {
                        "user": "Look up the 2024 presidential election results.",
                        "assistant": "Found national totals.",
                    }
                ],
                "expected_skill": "web-research",
                "needs_skill": True,
                "secondary_skills": ["data-analysis"],
                "lineage": "followup-election",
                "split": "train",
            },
            {
                "task": "hello there",
                "project": True,
                "expected_skill": None,
                "needs_skill": False,
                "lineage": "greeting",
                "split": "holdout",
            },
        ],
    )

    # Missing TAVILY_API_KEY rejects dataset requiring web-research with actionable message.
    with pytest.raises(ValueError, match="TAVILY_API_KEY"):
        run_optimizer(
            "skills", no_tavily_settings, dataset=dataset, output=tmp_path / "unused.json"
        )

    registry = skills.SkillRegistry.load(prod_skills_dir, fallback_to_bundled=True)
    loaded = optimize.datasets.load_skills_dataset(dataset, registry, settings=with_tavily_settings)
    expected_wire = skills.format_selector_task(
        "who won in Georgia?",
        [
            {
                "user": "Look up the 2024 presidential election results.",
                "assistant": "Found national totals.",
            }
        ],
    )
    assert loaded[0].task == expected_wire
    assert loaded[0].is_multi_turn is True
    assert loaded[0].secondary_skills == ["data-analysis"]
    assert loaded[0].lineage == "followup-election"
    assert loaded[0].split == "train"
    assert loaded[1].task == skills.format_selector_task("hello there", project=True)
    assert loaded[1].is_multi_turn is False

    # Calibration includes the supervisor's installed-skill snapshot.
    snapshot = tmp_path / "installed_skills.json"
    snapshot.write_text(
        json.dumps(
            ["---\nname: custom-audit\ndescription: Custom installed audit rules\n---\nAudit.\n"]
        ),
        encoding="utf-8",
    )
    installed_dataset = write_jsonl(
        tmp_path / "installed_skills.jsonl",
        [
            {"task": "Run custom audit", "expected_skill": "custom-audit", "split": "train"},
            {"task": "Say hi", "expected_skill": None, "split": "holdout"},
        ],
    )

    seen_candidates: list[set[str]] = []

    class FakeReAnchor:
        def __init__(self, _metric, **_kwargs):
            self.report = {
                "train_score_before": 0.5,
                "train_score": 1.0,
                "val_score_before": 0.5,
                "val_score": 1.0,
                "fitted": [{"field": "needs_skill", "parameter": "threshold", "value": 0.7}],
            }

        def compile(self, student, *, trainset, valset=None):
            seen_candidates.append({skill.name for skill in student.skills_by_field.values()})
            return student.deepcopy()

    installed_settings = settings.model_copy(update={"installed_skills_file": snapshot})
    lm = FakeSkillLM(skills.SkillRegistry.discover(installed_settings), lambda state, name: 0.1)
    monkeypatch.setattr(optimize.reanchor, "ReAnchor", FakeReAnchor)
    monkeypatch.setattr(dspy, "LM", lambda _model: lm)
    result = run_optimizer(
        "skills",
        installed_settings,
        dataset=installed_dataset,
        output=tmp_path / "installed_out.json",
        force=True,
    )
    assert result.saved is True
    assert seen_candidates == [{"charts", "custom-audit", "data-analysis"}]


def test_memory_dataset_normalizes_existing_memories_matching_runtime(tmp_path: Path) -> None:
    dataset = write_jsonl(
        tmp_path / "memory_norm.jsonl",
        [
            {
                "task": "Switch default currency to EUR.",
                "answer": "Updated default currency to EUR.",
                "existing_memories": [
                    {
                        "id": "m1",
                        "content": "Approved global memory: Default currency is USD.",
                        "scope": "global",
                        "approved": True,
                    },
                    {
                        "id": "m2",
                        "content": "Pending session memory: Draft batch size 32.",
                        "scope": "session",
                        "approved": False,
                    },
                    {
                        "id": "m3",
                        "content": "Explicit status memory.",
                        "scope": "session",
                        "status": "pending",
                    },
                    {
                        "id": "m4",
                        "content": "Fourth entry should be truncated like runtime [:3].",
                        "scope": "global",
                        "approved": True,
                    },
                ],
                "worth_saving": True,
                "action": "update",
                "scope": "global",
                "lineage": "currency-pref",
                "split": "train",
            }
        ],
    )
    rows = optimize.datasets.load_memory_dataset(dataset)
    assert len(rows) == 1
    assert rows[0].lineage == "currency-pref"
    assert rows[0].split == "train"
    assert rows[0].existing_memories == [
        {
            "id": "m1",
            "content": "Default currency is USD.",
            "scope": "global",
            "status": "approved",
        },
        {"id": "m2", "content": "Draft batch size 32.", "scope": "session", "status": "pending"},
        {"id": "m3", "content": "Explicit status memory.", "scope": "session", "status": "pending"},
    ]


def test_custom_temp_dir_rlm_dataset_fixture_id_fallback(
    settings: Settings, tmp_path: Path
) -> None:
    from tempfile import TemporaryDirectory

    # 1. Custom RLM JSONL in an isolated TemporaryDirectory without sibling fixtures.py
    # falls back to repo eval_datasets/fixtures.py.
    with TemporaryDirectory(prefix="fleet-test-custom-rlm-") as temp_dir:
        custom_jsonl = write_jsonl(
            Path(temp_dir) / "uploaded.jsonl",
            [
                {
                    "id": "custom-inv-1",
                    "lineage": "inv",
                    "split": "train",
                    "task": "Audit invoices",
                    "answer": "42",
                    "fixture_id": "data_dirty_invoices",
                    "verifier": {"type": "exact", "expected": "42"},
                }
            ],
        )
        loaded = optimize.datasets.load_rlm_dataset(custom_jsonl, settings=settings)
        assert len(loaded) == 1
        by_id, _any_web = optimize.rlm_cases.build_case_specs(loaded)
        files, _web = datasets.resolve_case_fixtures(by_id["custom-inv-1"])
        assert files and any(name.endswith(".csv") for name in files)

    # 2. Fallback to eval_datasets/fixtures/<fixture_id>/ directory when no fixtures.py defines it.
    custom_eval_dir = tmp_path / "custom_eval_datasets"
    fixture_dir = custom_eval_dir / "fixtures" / "dir_case_alpha"
    fixture_dir.mkdir(parents=True)
    (fixture_dir / "metrics.csv").write_text("k,v\na,10\n", encoding="utf-8")
    (fixture_dir / "web.json").write_text(
        json.dumps({"limit": 2, "searches": {}, "pages": {}}),
        encoding="utf-8",
    )
    dir_settings = settings.model_copy(update={"eval_datasets_dir": custom_eval_dir})

    with TemporaryDirectory(prefix="fleet-test-dir-fixture-") as temp_dir:
        dir_jsonl = write_jsonl(
            Path(temp_dir) / "uploaded_dir.jsonl",
            [
                {
                    "id": "dir-1",
                    "lineage": "dir",
                    "split": "train",
                    "task": "Read metrics.csv",
                    "answer": "10",
                    "fixture_id": "dir_case_alpha",
                    "verifier": {"type": "exact", "expected": "10"},
                },
                {
                    "id": "dir-traversal",
                    "lineage": "trav",
                    "split": "holdout",
                    "task": "Attempt traversal",
                    "answer": "no",
                    "fixture_id": "../secret",
                    "verifier": {"type": "exact", "expected": "no"},
                },
            ],
        )
        loaded_dir = optimize.datasets.load_rlm_dataset(dir_jsonl, settings=dir_settings)
        by_id_dir, _any_web_dir = optimize.rlm_cases.build_case_specs(loaded_dir)
        dir_files, dir_web = datasets.resolve_case_fixtures(by_id_dir["dir-1"])
        assert dir_files == {"metrics.csv": b"k,v\na,10\n"}
        assert dir_web == {"limit": 2, "searches": {}, "pages": {}}
        with pytest.raises((FileNotFoundError, KeyError)):
            datasets.resolve_case_fixtures(by_id_dir["dir-traversal"])


def _fake_branch_db(monkeypatch: pytest.MonkeyPatch, runs: list) -> list[bool]:
    disposed: list[bool] = []

    class FakeSession:
        async def scalars(self, _query):
            return SimpleNamespace(all=lambda: runs)

    @asynccontextmanager
    async def fake_sessionmaker():
        yield FakeSession()

    class FakeEngine:
        async def dispose(self):
            disposed.append(True)

    monkeypatch.setattr(db, "create_db", lambda _s: (FakeEngine(), fake_sessionmaker))
    return disposed


def _file_tree(files) -> dict:
    return {"type": "data-file-tree", "id": "r:file-tree", "data": {"files": files}}


def _run(**fields: object) -> SimpleNamespace:
    """A historical root run row, outside any project unless the test says otherwise."""
    return SimpleNamespace(**{"project_inputs": None, "project_policy": None, **fields})


async def test_load_rlm_examples_from_db_skips_runs_without_replayable_inputs(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = [
        _run(
            id="text",
            prompt="Quick math",
            answer="4",
            ui_parts=[
                _file_tree([]),
                {
                    "type": "data-run-activity",
                    "data": dict(kind="project_catalog", preview=True, status="completed", count=0),
                },
            ],
            project_policy={"instructions": "Answer in euros.", "version": 2},
        ),
        *[
            _run(
                id=kind,
                prompt="What was it?",
                answer="30",
                project_inputs=[],
                project_policy={"version": 1},
                ui_parts=[
                    _file_tree([]),
                    {"type": "data-run-activity", "data": {"kind": kind, "memories": 1}},
                ],
            )
            for kind in (
                "project_search",
                "project_catalog",
                "project_excerpt",
                "memory",
                "omitted",
            )
        ],
        _run(
            id="reviewed-skill",
            prompt="Apply the approved method",
            answer="30",
            project_policy={"version": 1},
            ui_parts=[
                _file_tree([]),
                {"type": "data-skills", "data": {"skills": [{"name": "audit"}]}},
            ],
        ),
        # Project files are read by revision at admission; replay cannot restore those bytes.
        _run(
            id="project",
            prompt="Total the ledger",
            answer="30",
            ui_parts=[_file_tree([])],
            project_inputs=[{"file_id": "v1", "path": "sources/ledger.csv", "revision": 1}],
        ),
        # Input A was uploaded, B overwrote it during the turn and C was generated. The
        # final tree describes B/C, never A, so the run cannot be replayed honestly.
        _run(
            id="files",
            prompt="Summarize sales.csv",
            answer="Total is 42",
            ui_parts=[
                _file_tree(
                    [
                        {"path": "files/sales.csv", "kind": "artifact", "sha256": "b" * 64},
                        {"path": "files/chart.png", "kind": "artifact", "sha256": "c" * 64},
                    ]
                )
            ],
        ),
        _run(id="legacy", prompt="Old turn", answer="ok", ui_parts=[]),
        _run(
            id="broken",
            prompt="Broken tree",
            answer="ok",
            ui_parts=[{"type": "data-file-tree", "id": "r:file-tree", "data": {"files": None}}],
        ),
    ]
    disposed = _fake_branch_db(monkeypatch, runs)
    examples, skipped = await optimize.datasets.load_rlm_examples_from_db(
        BRANCH_URL, settings, limit=10
    )
    assert disposed == [True]
    assert [example.case_id for example in examples] == ["db-run-text"]
    assert examples[0].task == "Quick math"
    assert examples[0].answer == "4"
    assert examples[0].files_manifest == []
    assert examples[0].project_instructions == "Answer in euros."
    assert skipped == {
        "malformed_file_provenance": 1,
        "missing_file_provenance": 1,
        "project_context": 6,
        "project_files": 1,
        "workspace_files": 1,
    }


def test_historical_rlm_runs_without_replayable_cases_fail_before_rollout(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = [
        _run(id="files", prompt="Read a.txt", answer="A", ui_parts=[_file_tree([{"path": "a"}])]),
        _run(id="legacy", prompt="Old turn", answer="ok", ui_parts=[]),
    ]
    _fake_branch_db(monkeypatch, runs)
    with pytest.raises(ValueError, match="No replayable historical RLM runs") as raised:
        optimize.rlm_search._experiment_examples(worker_run("rlm", settings, limit=10))
    message = str(raised.value)
    assert "All 2 candidate runs were skipped" in message
    assert "workspace files whose original bytes are not recorded" in message
    assert "--dataset" in message


def test_skill_dataset_primary_type_and_unavailable_exclusions():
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
