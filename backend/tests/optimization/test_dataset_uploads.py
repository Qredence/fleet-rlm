"""Uploading, summarizing and deleting datasets, and what a run later accepts."""

import json
import os
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from fleet_rlm import api, datasets
from fleet_rlm.http import optimizations as optimization_routes
from fleet_rlm.optimize.datasets import load_rlm_dataset, load_skills_dataset
from fleet_rlm.resources import BACKEND_ROOT
from fleet_rlm.skills import SkillRegistry
from fleet_rlm.storage import StorageError


def _valid_memory_jsonl() -> bytes:
    rows = [
        {
            "task": "Remember timezone UTC",
            "worth_saving": True,
            "action": "insert",
            "scope": "global",
            "lineage": "tz-1",
            "split": "train",
        },
        {
            "task": "Hello there",
            "worth_saving": False,
            "action": "skip",
            "scope": "session",
            "lineage": "greet-1",
            "split": "holdout",
        },
    ]
    return ("\n".join(json.dumps(r) for r in rows) + "\n").encode("utf-8")


@pytest.mark.parametrize(
    ("override", "message"),
    [
        (
            {"input_files": {"note.txt": {"encoding": "base64", "data": "bad!"}}},
            "input_files.note.txt: Only base64 data",
        ),
        ({"input_files": {"note.txt": 123}}, "input_files.note.txt: must be text"),
        ({"input_files": {"note.txt": "\ud800"}}, "input_files.note.txt: 'utf-8' codec"),
        ({"max_expected_actions": True}, "max_expected_actions: Input should be a valid integer"),
        ({"verifier": {"type": []}}, "verifier: Input tag"),
        ({"answer": None}, "nonempty string"),
        ({"answer": 123, "verifier": {"type": "exact"}}, "must be a string"),
        ({"prior_turns": 0}, "prior_turns: Input should be a valid list"),
        ({"split": "test"}, "split: Input should be 'train', 'val' or 'holdout'"),
        ({"lineage": " "}, "nonempty string"),
    ],
)
async def test_rlm_dataset_upload_and_cli_reject_the_same_row(
    opt_app, tmp_path: Path, override: dict, message: str
) -> None:
    payload = (
        "\n"
        + "\n".join(json.dumps({"task": "Read", "answer": "Done", **override}) for _ in range(3))
    ).encode()
    path = tmp_path / "invalid.jsonl"
    path.write_bytes(payload)

    result = await opt_app.client.post(
        "/api/optimizations/datasets",
        data={"target": "rlm"},
        files={"file": (path.name, payload, "application/x-ndjson")},
    )

    assert result.status_code == 422
    assert result.json()["detail"].startswith("Line 2:")
    assert message in result.json()["detail"]
    assert opt_app.storage.put_calls == 0
    assert not opt_app.store.datasets
    with pytest.raises(datasets.DatasetValidationError, match=rf":2:.*{message}"):
        load_rlm_dataset(path)


async def test_rlm_dataset_upload_and_cli_preserve_valid_fixtures_and_splits(
    opt_app, tmp_path: Path
) -> None:
    payload = (
        "\n"
        + "\n".join(
            json.dumps(
                {
                    "task": "Read",
                    "answer": "Done",
                    "split": f" {split} ",
                    "lineage": f" family-{split} ",
                    "input_files": {
                        "note.txt": "héllo",
                        "binary.bin": {"encoding": "base64", "data": "AP8="},
                    },
                }
            )
            for split in ("train", "val", "holdout")
        )
    ).encode()
    path = tmp_path / "valid.jsonl"
    path.write_bytes(payload)
    result = await opt_app.client.post(
        "/api/optimizations/datasets",
        data={"target": "rlm"},
        files={"file": (path.name, payload, "application/x-ndjson")},
    )
    assert result.status_code == 201, result.text
    assert opt_app.storage.put_calls == 1
    examples = load_rlm_dataset(path)
    assert [(ex.case_id, ex.split, ex.lineage) for ex in examples] == [
        (f"row-{index}", split, f"family-{split}")
        for index, split in enumerate(("train", "val", "holdout"), 1)
    ]
    assert all(
        ex.input_files == {"note.txt": "héllo".encode(), "binary.bin": bytes((0, 255))}
        for ex in examples
    )


async def test_malformed_verifier_uploads_but_stops_a_run(opt_app, tmp_path: Path) -> None:
    row = {"task": "Read", "verifier": {"type": "rubric", "required_facts": "one fact"}}
    payload = "\n".join([json.dumps(row)] * 3).encode()
    path = tmp_path / "rubric.jsonl"
    path.write_bytes(payload)
    result = await opt_app.client.post(
        "/api/optimizations/datasets",
        data={"target": "rlm"},
        files={"file": (path.name, payload, "application/x-ndjson")},
    )
    assert result.status_code == 201, result.text
    problem = ":1: verifier: rubric.required_facts: Input should be a valid list"
    with pytest.raises(datasets.DatasetValidationError, match=problem):
        load_rlm_dataset(path)


async def test_skill_dataset_upload_and_cli_agree_on_leading_pins(opt_app, tmp_path: Path):
    runtime = api.app.state.runtime
    bundled = SkillRegistry.load(BACKEND_ROOT / "skills")
    registry = SkillRegistry((*runtime.skills.skills, bundled.pin_names()["xlsx"]))
    api.app.state.runtime = replace(runtime, skills=registry)
    path = tmp_path / "leading-pins.jsonl"
    row = {"task": "@xlsx Inspect the workbook"}
    unpinned = {"task": "Describe what @xlsx can do"}

    async def upload(first_row):
        payload = "\n".join(map(json.dumps, (first_row, unpinned))).encode()
        path.write_bytes(payload)
        return await opt_app.client.post(
            "/api/optimizations/datasets",
            data={"target": "skills"},
            files={"file": (path.name, payload, "application/x-ndjson")},
        )

    rejected = await upload({**row, "forbidden_skills": ["xlsx"]})
    assert rejected.status_code == 422
    assert rejected.json()["detail"] == "Line 1: expected and forbidden skills overlap"
    assert opt_app.storage.put_calls == 0
    with pytest.raises(datasets.DatasetValidationError, match="expected and forbidden"):
        load_skills_dataset(path, registry, settings=opt_app.settings)

    accepted = await upload(row)
    assert accepted.status_code == 201, accepted.text
    metadata = accepted.json()
    assert metadata["summary_json"]["positive_count"] == 1
    assert metadata["summary_json"]["negative_count"] == 1
    preview = await opt_app.client.get(f"/api/optimizations/datasets/{metadata['id']}/preview")
    assert preview.status_code == 200 and preview.json()["rows"] == [row, unpinned]
    examples = load_skills_dataset(path, registry, settings=opt_app.settings)
    assert [example.expected_skills for example in examples] == [["xlsx"], []]
    assert examples[0].pinned_skills == ["xlsx"]

    updated_labels = registry.label_names(opt_app.settings)
    assert "spreadsheet-audit" not in updated_labels
    without_xlsx = dict(updated_labels)
    del without_xlsx["xlsx"]
    for labels, count in ((without_xlsx, 0), (updated_labels, 1)):
        summary = optimization_routes._summarize_builtin("skills", "builtin:skills", path, labels)
        assert summary is not None and summary.summary_json["positive_count"] == count


def test_builtin_dataset_summary_skips_non_regular_files(tmp_path: Path) -> None:
    fifo = tmp_path / "skills.jsonl"
    os.mkfifo(fifo)
    # Reading a FIFO would block the dataset list, so it is treated as missing.
    with pytest.raises(FileNotFoundError):
        optimization_routes._summarize_builtin("skills", "builtin:skills", fifo, {})


async def test_verifier_only_rlm_answers_match_upload_and_cli(opt_app, tmp_path: Path) -> None:
    common = {"task": " Return OK ", "verifier": {"type": "exact", "expected": "OK"}}
    rows = [
        {**common, "answer": None},
        {**common},
        {**common, "answer": "OK", "prior_turns": [{"user": "before", "assistant": "after"}]},
    ]
    payload = "\n".join(map(json.dumps, rows)).encode()
    path = tmp_path / "verifier.jsonl"
    path.write_bytes(payload)
    result = await opt_app.client.post(
        "/api/optimizations/datasets",
        data={"target": "rlm"},
        files={"file": (path.name, payload, "application/x-ndjson")},
    )
    assert result.status_code == 201, result.text
    examples = load_rlm_dataset(path)
    assert [ex.answer for ex in examples] == ["", "", "OK"]
    assert all(ex.task == "Return OK" and ex.verifier == common["verifier"] for ex in examples)
    assert examples[-1].prior_turns == rows[-1]["prior_turns"]


async def test_dataset_storage_caching_and_guards(opt_app, monkeypatch) -> None:
    client = opt_app.client
    storage = opt_app.storage

    # Built-in discovery includes storage_backend='builtin' and caches by mtime+size
    listed = (await client.get("/api/optimizations/datasets")).json()
    assert [item["id"] for item in listed] == ["builtin:skills", "builtin:memory", "builtin:rlm"]
    assert all(item["storage_backend"] == "builtin" for item in listed)

    with monkeypatch.context() as unavailable:
        summarize = optimization_routes._summarize_builtin

        def without_web(target, *args):
            if target == "skills":
                raise datasets.DatasetValidationError("Web skill is unavailable")
            return summarize(target, *args)

        unavailable.setattr(optimization_routes, "_summarize_builtin", without_web)
        remaining = await client.get("/api/optimizations/datasets")
        assert [item["target"] for item in remaining.json()] == ["memory", "rlm"]

    with monkeypatch.context() as cache_patch:
        cache_patch.setattr(
            datasets,
            "validate_and_summarize_jsonl",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should hit mtime+size cache")),
        )
        cached_list = (await client.get("/api/optimizations/datasets")).json()
        assert [item["id"] for item in cached_list] == [
            "builtin:skills",
            "builtin:memory",
            "builtin:rlm",
        ]

    preview = await client.get("/api/optimizations/datasets/builtin:skills/preview?limit=1")
    assert preview.status_code == 200
    assert preview.json()["dataset"]["storage_backend"] == "builtin"
    assert len(preview.json()["rows"]) == 1

    # Secret pattern rejection
    bad_secret = await client.post(
        "/api/optimizations/datasets",
        data={"target": "skills"},
        files={
            "file": (
                "leak.jsonl",
                b'{"task": "sk-secretsecretsecret12345", "needs_skill": false}\n'
                b'{"task": "hello", "needs_skill": false}\n',
                "text/plain",
            )
        },
    )
    assert bad_secret.status_code == 422

    conflicting_labels = await client.post(
        "/api/optimizations/datasets",
        data={"target": "skills"},
        files={
            "file": (
                "conflicting-skills.jsonl",
                b'{"task":"Work with the table","pinned_skills":["table"],'
                b'"forbidden_skills":["table"]}\n',
                "text/plain",
            )
        },
    )
    assert conflicting_labels.status_code == 422
    assert "expected and forbidden skills overlap" in conflicting_labels.json()["detail"]

    # Control characters in name rejected
    bad_name = await client.post(
        "/api/optimizations/datasets",
        data={"target": "memory", "name": "bad\x00name"},
        files={"file": ("mem.jsonl", _valid_memory_jsonl(), "application/x-ndjson")},
    )
    assert bad_name.status_code == 422

    # Unknown skill rejection
    bad_skill = await client.post(
        "/api/optimizations/datasets",
        data={"target": "skills"},
        files={
            "file": (
                "unknown.jsonl",
                b'{"task": "Run", "needs_skill": true, "expected_skill": "missing"}\n'
                b'{"task": "Hi", "needs_skill": false}\n',
                "text/plain",
            )
        },
    )
    assert bad_skill.status_code == 422

    # Valid Neon S3 upload + duplicate-before-write check + SHA cache hit + delete
    neon_resp = await client.post(
        "/api/optimizations/datasets",
        data={"target": "memory", "name": "custom-mem.jsonl", "storage_backend": "neon"},
        files={"file": ("custom-mem.jsonl", _valid_memory_jsonl(), "application/x-ndjson")},
    )
    assert neon_resp.status_code == 201, neon_resp.text
    neon_body = neon_resp.json()
    assert neon_body["storage_backend"] == "neon"
    assert storage.put_calls == 1
    assert len(storage.objects) == 1

    # Duplicate name fails with 409 BEFORE touching S3!
    dup_resp = await client.post(
        "/api/optimizations/datasets",
        data={"target": "memory", "name": "custom-mem.jsonl", "storage_backend": "neon"},
        files={"file": ("custom-mem.jsonl", _valid_memory_jsonl(), "application/x-ndjson")},
    )
    assert dup_resp.status_code == 409
    assert storage.put_calls == 1

    # Preview hits host SHA-256 cache warmed on upload (0 S3 downloads)
    ds_preview = await client.get(f"/api/optimizations/datasets/{neon_body['id']}/preview")
    assert ds_preview.status_code == 200
    assert ds_preview.json()["rows"][0]["task"] == "Remember timezone UTC"
    assert storage.download_calls == 0

    # Delete custom Neon dataset cleans S3
    deleted = await client.delete(f"/api/optimizations/datasets/{neon_body['id']}")
    assert deleted.status_code == 204
    assert len(storage.objects) == 0

    # Uploads take no other storage backend
    rejected = await client.post(
        "/api/optimizations/datasets",
        data={"target": "memory", "name": "other.jsonl", "storage_backend": "daytona_volume"},
        files={"file": ("other.jsonl", _valid_memory_jsonl(), "application/x-ndjson")},
    )
    assert rejected.status_code == 422
    assert storage.put_calls == 1

    # A cache miss downloads once, and the next preview reads the private host cache
    created = await client.post(
        "/api/optimizations/datasets",
        data={"target": "memory", "name": "evicted.jsonl"},
        files={"file": ("evicted.jsonl", _valid_memory_jsonl(), "application/x-ndjson")},
    )
    dataset_id, digest = created.json()["id"], created.json()["sha256"]
    cached_file = opt_app.settings.artifact_cache_dir / f"{digest}.jsonl"
    cached_file.unlink()
    for _ in range(2):
        preview = await client.get(f"/api/optimizations/datasets/{dataset_id}/preview")
        assert preview.status_code == 200
        assert storage.download_calls == 1
    assert cached_file.is_file()
    assert (opt_app.settings.artifact_cache_dir.stat().st_mode & 0o777) == 0o700

    # A failed delete stays pending, and retrying it cleans the object and its row
    with monkeypatch.context() as offline:
        offline.setattr(storage, "delete_object", AsyncMock(side_effect=StorageError("offline")))
        failed = await client.delete(f"/api/optimizations/datasets/{dataset_id}")
        assert failed.status_code == 503
        assert opt_app.store.datasets[UUID(dataset_id)].summary_json["deletion_pending"]
        preview = await client.get(f"/api/optimizations/datasets/{dataset_id}/preview")
        assert preview.status_code == 409
    retried = await client.delete(f"/api/optimizations/datasets/{dataset_id}")
    assert retried.status_code == 204
    assert not cached_file.exists()
    assert storage.objects == {}
    assert opt_app.store.datasets == {}

    # Cannot delete builtin
    del_builtin = await client.delete("/api/optimizations/datasets/builtin:skills")
    assert del_builtin.status_code == 400
