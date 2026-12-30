"""Plan paired Fleet follow-ups offline. --live uses an isolated server with tracing.

Each attempt gets a fresh project. Only A manually reattaches files. Provisioning
is measured separately from the one user attachment per family.
"""

import argparse
import asyncio
import csv
import hashlib
import json
import random
import re
import runpy
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import httpx
from mlflow import MlflowClient
from mlflow.exceptions import MlflowException
from workflow_evidence import workspace_trace_root, workspace_trace_usage
from workflow_http import chat_frames, chat_payload, message_text

from fleet_rlm.config import Settings


@dataclass(frozen=True)
class Family:
    name: str
    filename: str
    content: str
    follow_ups: tuple[tuple[str, str], ...]


FAMILIES = (
    Family(
        "ledger",
        "ledger.csv",
        "region,amount\nNorth,120\nSouth,75\nNorth,40\nEast,210\nSouth,95\nWest,60\n",
        (
            (
                "What is the total of the amount column? Reply with the number only.",
                "600",
            ),
            (
                "Which region has the largest total amount? Reply with the region only.",
                "East",
            ),
            ("How many rows have an amount above 90? Reply with the number only.", "3"),
        ),
    ),
    Family(
        "inventory",
        "inventory.csv",
        "sku,qty,unit_price\nA-100,12,2.50\nB-200,4,10.00\nC-300,30,1.20\nD-400,7,8.00\n",
        (
            (
                "What is the stock value, the sum of qty times unit_price? Two decimals only.",
                "162.00",
            ),
            ("Which sku has the lowest qty? Reply with the sku only.", "B-200"),
            ("How many skus have qty below 10? Reply with the number only.", "2"),
        ),
    ),
)


def schedule(families, repeats, seed):
    rows = []
    for family in families:
        for repeat in range(1, repeats + 1):
            for number, (question, expected) in enumerate(family.follow_ups, 1):
                order = "AB" if (seed + len(rows) // 2) % 2 == 0 else "BA"
                for arm in order:
                    rows.append(
                        {
                            "attempt": f"{family.name}-{number}-{repeat}-{arm}",
                            "family": family.name,
                            "repeat": repeat,
                            "arm": arm,
                            "question": question,
                            "files": [(family.filename, family.content)],
                            "expected": expected,
                            "sha256": hashlib.sha256(
                                family.content.encode()
                            ).hexdigest(),
                            "verdict": "scheduled",
                        }
                    )
    return rows


DATASET = Path(__file__).resolve().parents[1] / "backend/eval_datasets/project-reuse-v1"


def study(repeats, seed, smoke=False):
    if smoke:
        cases = [
            {
                "family": "smoke",
                "variant": "sum",
                "question": "Sum the values in check.csv. Reply with the number only.",
                "expected": "43",
                "files": [("check.csv", "value\n12\n31\n")],
                "required": ["check.csv"],
            }
        ]
    else:
        cases = list(runpy.run_path(str(DATASET / "fixtures.py"))["cases"]())
    rows = []
    for case in cases:
        for repeat in range(1, repeats + 1):
            order = "AB" if (seed + len(rows) // 2) % 2 == 0 else "BA"
            for arm in order:
                rows.append(
                    dict(
                        case,
                        repeat=repeat,
                        arm=arm,
                        verdict="scheduled",
                        attempt=f"{case['family']}-{case['variant']}-{repeat}-{arm}",
                    )
                )
    return rows


TRANSFER_SKILL = "data-analysis"
TRANSFER_DIGEST = "879933e6ca971b09184050b38415ec51f7d9a538d78278d97a85850187393f98"
TRANSFER_TASKS = ("gross", "update", "net")
# Development only. Never use these records for a held-out comparison.
TRANSFER_PROJECTS = {
    "Harbor": (
        "order,shipped,returned\nH17,21,3\nH42,17,1\n",
        "Saved gross shipments: 34 units.\n",
        "order,shipped,returned\nH17,21,3\nH42,26,4\n",
    ),
    "Orchard": (
        "returned,order,shipped\n2,O93,16\n5,O61,32\n1,O38,11\n",
        "Saved gross shipments: 65 units.\n",
        "returned,order,shipped\n2,O93,16\n6,O61,37\n1,O38,11\n",
    ),
}


def transfer_case(family, task):
    first, report, replacement = TRANSFER_PROJECTS[family]
    files = [("shipments.csv", first), ("report.txt", report)]
    if task != "gross":
        files.append(("shipments.csv", replacement))
    scope = "net" if task == "net" else "gross"
    question = (
        f"Reconcile current {scope} units against the saved gross report. "
        "Gross means shipped. Net means shipped less returned. "
        "Give the current total, saved total and signed difference (current minus saved). "
        f"Save {task}.csv with columns order,shipped,returned,units using the requested scope."
    )
    return files, question


def transfer_evidence(sources, opened, pinned, outputs):
    """Both verified current files and the exact route must survive persistence."""
    expected = {TRANSFER_SKILL: TRANSFER_DIGEST} if pinned else {}
    if outputs != [expected] or set(sources) != {"shipments.csv", "report.txt"}:
        return False
    by_id = {src["file_id"]: src for src in sources.values()}
    verified = set()
    for item in opened:
        source = by_id.get(item.get("file_id"))
        if source is None or item.get("historical") is not False:
            return False
        # A reused open carries no digest. Accept it only after a verified open.
        if "sha256" in item:
            verified.add(item["file_id"])
        elif not item.get("reused") or item["file_id"] not in verified:
            return False
        if any(
            item.get(k) != v
            for k, v in source.items()
            if k != "sha256" or "sha256" in item
        ):
            return False
    return verified == set(by_id)


def check_reconciliation(files, task, answer, table):
    """Check the downloaded rows and totals independently of the simulated worker."""
    current = dict(files)
    if set(current) != {"shipments.csv", "report.txt"}:
        return False
    rows = list(csv.DictReader(current["shipments.csv"].splitlines()))
    expected = []
    for row in rows:
        units = int(row["shipped"])
        if task == "net":
            units -= int(row["returned"])
        expected.append({**row, "units": str(units)})
    reader = csv.DictReader(table.splitlines())
    if reader.fieldnames != ["order", "shipped", "returned", "units"]:
        return False
    actual = list(reader)
    if len(actual) != len(expected) or any(row not in actual for row in expected):
        return False
    total = sum(int(row["units"]) for row in expected)
    saved = int(current["report.txt"].split()[-2])
    scope = "net" if task == "net" else "gross"
    return answer == (
        f"Offline simulation · {scope} {total} units · saved gross {saved} units · "
        f"difference {total - saved:+d} units"
    )


def method_pair(family, skill, seed):
    """Compare one reviewed bundled Skill with disabled Skills on changed inputs."""
    path = DATASET.parents[1] / "skills" / skill / "SKILL.md"
    if not re.fullmatch(r"[a-z0-9-]+", skill) or not path.is_file():
        raise ValueError("Choose an existing bundled Skill")
    pair = [
        r for r in study(1, seed) if r["family"] == family and r["variant"] == "update"
    ]
    if not pair:
        raise ValueError("Unknown study family")
    for row in pair:
        arm = "B" if row["arm"] == "A" else "C"
        row.update(
            arm=arm,
            attempt=f"{family}-method-{arm}",
            method=skill,
            method_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        )
    return pair


def verdict(row):
    if row.get("halt") in DISQUALIFYING:
        return "blocked"
    if row["failed"]:
        return "execution_failure"
    if not row.get("project_id"):
        return "missing_evidence"
    if row.get("artifact") and not row.get("artifact_verified"):
        return "incorrect_artifact"
    if row["arm"] != "A":
        sources = row.get("sources") or [dict(row["source"], sha256=row["sha256"])]
        by_id = {src["file_id"]: src for src in sources}
        missing = row.get("variant") == "missing"
        if missing and not any(
            d["kind"] == "project_catalog" and d["status"] == "completed"
            for d in row.get("discovery", [])
        ):
            return "missing_evidence"
        verified = set()
        for item in row["opened"]:
            source = by_id.get(item.get("file_id"))
            if (
                not source
                or source["project_id"] != row["project_id"]
                or item.get("historical") is not False
                or any(item.get(k) != v for k, v in source.items() if k != "sha256")
            ):
                return "incorrect_evidence"
            if item.get("sha256"):
                if item["sha256"] != source["sha256"]:
                    return "incorrect_evidence"
                verified.add(source["path"].removeprefix("sources/"))
        if (not missing and not verified) or not set(
            row.get("required", [])
        ) <= verified:
            return "missing_evidence"
    elif row["opened"] or row["upload_sha256"] != row["sha256"]:
        return "incorrect_evidence"
    if not row.get("run_id") or not row.get("trace_id") or not row.get("actions"):
        return "missing_evidence"
    if not row.get("trace_verified") or not row.get("submitted"):
        return "missing_evidence"
    if "variant" in row and (
        not row.get("prompt_verified")
        or set(row.get("skills", [])) != set(row.get("skill_digests", {}))
    ):
        return "missing_evidence"
    if "method" in row:
        expected = {row["method"]: row["method_sha256"]} if row["arm"] == "C" else {}
        if row.get("skill_digests") != expected:
            return "incorrect_method"
    if row["answer"].strip().casefold() != row["expected"].casefold():
        return "incorrect_answer"
    review = row.get("review")
    if review is None:
        return "awaiting_review"
    if review.get("supported") is not True or review.get("unsupported_claims") != []:
        return "unsupported"
    qualifies = row["eligible"] if "eligible" in row else eligible(row)
    if not qualifies:
        return "ineligible"
    return "verified"


def metered(row):
    usage = row.get("usage") or {}
    models = row.get("models")
    return (
        bool(row.get("trace_verified"))
        and all(usage.get(k) is not None for k in ("input_tokens", "output_tokens"))
        and bool(models)
        and all(m.get("cached") is False for m in models)
    )


def eligible(row):
    return bool(row.get("submitted")) and metered(row)


# Disqualifying halts are never scored and cannot be resumed.
DISQUALIFYING = {"disclosure", "overwrite", "cache"}
# Development servers use the default experiment. Live studies need their own.
DEFAULT_EXPERIMENT = Settings.model_fields["mlflow_experiment"].default


def blocking(row):
    """Return why the live run must stop, or None when the attempt can be scored."""
    opened = row.get("opened") or []
    if (row["arm"] == "A" and opened) or any(
        o.get("project_id") != row.get("project_id") for o in opened
    ):
        return "disclosure"
    if "heads_after" in row and row["heads_after"] != row.get("heads_before"):
        return "overwrite"
    if any(m.get("cached") is True for m in row.get("models") or []):
        return "cache"
    if row.get("error") or row.get("failure") == "infrastructure":
        return "infrastructure"
    if (
        not (row.get("run_id") and row.get("trace_id") and row.get("prompt_verified"))
        or not metered(row)
        or set(row.get("skills", [])) != set(row.get("skill_digests", {}))
    ):
        return "telemetry"
    return None


def metrics(activity):
    # The stream sends multiple updates per id. Count only the last state.
    events = list({r["id"]: r for r in activity}.values())
    # Each extra LM request within one prediction is a retry, including syntax corrections.
    predictions = {
        r["id"] for r in events if r["kind"] == "predict" and r.get("role") == "primary"
    }
    calls = Counter(
        r["parent_id"]
        for r in events
        if r["kind"] == "model" and r.get("parent_id") in predictions
    )
    opened = []
    for r in events:
        if r["kind"] == "project_file" and r["status"] == "completed":
            item = {
                k: r.get(k)
                for k in (
                    "project_id",
                    "file_id",
                    "path",
                    "revision",
                    "historical",
                    "reused",
                )
            }
            digest = r.get("evidence", {}).get("outputs", {}).get("Verified SHA-256")
            if digest:
                item["sha256"] = digest
            opened.append(item)
    return {
        "opened": opened,
        "recovery_calls": sum(n - 1 for n in calls.values()),
        "discovery": [
            {k: r.get(k) for k in ("kind", "status", "reused", "elapsed_ms")}
            for r in events
            if r["kind"].startswith("project_")
        ],
        "models": [
            {
                k: r.get(k)
                for k in (
                    "role",
                    "model",
                    "input_tokens",
                    "output_tokens",
                    "cached",
                    "elapsed_ms",
                )
            }
            for r in events
            if r["kind"] == "model"
        ],
        "parses": [
            (r["status"], r.get("error")) for r in events if r["kind"] == "output_parse"
        ],
    }


class Pilot:
    def __init__(self, client: httpx.AsyncClient, tracker: MlflowClient | None):
        self.client = client
        self.tracker = tracker
        self.sessions: list[str] = []
        self.projects: list[str] = []

    async def call(self, method: str, path: str, **kwargs) -> httpx.Response:
        response = await self.client.request(method, path, **kwargs)
        response.raise_for_status()
        return response

    async def session(self, label: str, project_id: str) -> str:
        if not project_id:
            raise ValueError("Pilot requires a project")
        body = {"title": label, "project_id": project_id}
        session = (await self.call("POST", "/api/sessions", json=body)).json()
        if session["project_id"] != project_id:
            raise ValueError("Pilot thread belongs to the wrong project")
        session_id = session["id"]
        self.sessions.append(session_id)
        return session_id

    async def upload(self, session_id, filename, content):
        files = {"file": (filename, content.encode())}
        record = (
            await self.call("POST", f"/api/sessions/{session_id}/files", files=files)
        ).json()
        if record["sha256"] != hashlib.sha256(content.encode()).hexdigest():
            raise ValueError("Fixture upload mismatch")
        return record

    async def publish(
        self, session_id, project_id, filename, content, previous, revision
    ):
        record = await self.upload(session_id, filename, content)
        save = {
            "path": f"sources/{filename}",
            "expected_file_id": previous,
            "source": {
                "kind": "file",
                "session_id": session_id,
                "sha256": record["sha256"],
                "file_id": record["id"],
            },
        }
        saved = (
            await self.call("POST", f"/api/projects/{project_id}/files", json=save)
        ).json()
        if (
            saved["project_id"] != project_id
            or saved["revision"] != revision
            or saved["sha256"] != record["sha256"]
            or saved["path"] != save["path"]
        ):
            raise ValueError("Fixture publication mismatch")
        return {
            "project_id": project_id,
            "file_id": saved["id"],
            "revision": revision,
            "path": save["path"],
            "sha256": record["sha256"],
        }

    async def heads(self, project_id):
        page = (
            await self.call("GET", f"/api/projects/{project_id}/files?limit=100")
        ).json()
        return sorted(
            [f["path"], f["id"], f["revision"], f["sha256"]] for f in page["files"]
        )

    async def follow_up(self, row):
        started = time.monotonic()
        shared = row["arm"] != "A"
        name = f"Pilot {row['attempt']}-{uuid4().hex[:8]}"
        project = (await self.call("POST", "/api/projects", json={"name": name})).json()
        row["project_id"] = project["id"]
        self.projects.append(project["id"])
        if "method" in row:
            names = [row["method"]] if row["arm"] == "C" else []
            await self.call(
                "PUT",
                f"/api/projects/{project['id']}/policy",
                json={
                    "expected_version": project["policy_version"],
                    "skill_allowlist": names,
                    "default_pins": names,
                },
            )
        files = row["files"]
        current = dict(files)
        if shared:
            setup = await self.session("Source publications", project["id"])
            row["setup_session_id"] = setup
            heads = {}
            for revision, (filename, content) in enumerate(files, 1):
                previous = heads.get(filename, {}).get("file_id")
                heads[filename] = await self.publish(
                    setup, project["id"], filename, content, previous, revision
                )
            row.update(sources=list(heads.values()), pinned_revision=len(files))
        session_id = await self.session(row["attempt"], project["id"])
        row["session_id"] = session_id
        if not shared:
            row["sha256"] = {
                k: hashlib.sha256(v.encode()).hexdigest() for k, v in current.items()
            }
            row["upload_sha256"] = {
                k: (await self.upload(session_id, k, v))["sha256"]
                for k, v in current.items()
            }
        row.update(
            setup_seconds=time.monotonic() - started,
            reuploads=0 if shared else len(current),
        )
        prompt = row["question"]
        if "variant" not in row:
            prompt = f"Use {files[0][0]}. {prompt}"
        row["heads_before"] = await self.heads(project["id"])
        started = time.monotonic()
        response = await self.client.post(
            f"/api/sessions/{session_id}/chat", json=chat_payload(prompt), timeout=600
        )
        frames = chat_frames(response.text) if response.is_success else []
        errors = [
            frame.get("errorText") for frame in frames if frame["type"] == "error"
        ]
        messages = (
            await self.call("GET", f"/api/sessions/{session_id}/messages")
        ).json()
        saved = messages[-1] if messages and messages[-1]["role"] == "assistant" else {}
        parts = saved.get("parts", [])
        row["prompt_verified"] = (
            len(messages) == 2
            and messages[0]["role"] == "user"
            and message_text(messages[0]) == prompt
        )
        activity = [p["data"] for p in parts if p["type"] == "data-run-activity"]
        details = next(
            (p["data"] for p in parts if p["type"] == "data-turn-details"), {}
        )
        match = re.search(r"traceId=(tr-[a-f0-9]{32})", details.get("trace_url") or "")
        completion = details.get("completion")
        complete_stream = response.is_success and response.text.rstrip().endswith(
            "data: [DONE]"
        )
        clean = (
            complete_stream
            and any(
                f["type"] == "finish" and f.get("finishReason") == "stop"
                for f in frames
            )
            and not errors
            and bool(saved)
        )
        failed = not clean or completion != "submit"
        row.update(
            **metrics(activity),
            run_id=saved.get("id"),
            errors=errors,
            answer=message_text(saved) if saved else "",
            seconds=time.monotonic() - started,
            failed=failed,
            actions=details.get("root_actions"),
            completion=completion,
            trace_id=match[1] if match else None,
        )
        row["heads_after"] = await self.heads(project["id"])
        cells = [p for p in parts if p["type"] == "tool-python_exec"]
        row["python_errors"] = sum(p["state"] == "output-error" for p in cells)
        row["submitted"] = any(p["type"] == "data-python-submission" for p in parts)
        row["skills"] = [
            s["name"]
            for p in parts
            if p["type"] == "data-skills"
            for s in p["data"]["skills"]
        ]
        row["source_bytes"] = sum(
            len(v.encode()) for _, v in (files if shared else current.items())
        )
        row["skill_digests"] = next(
            (
                r["evidence"]["outputs"]["Selected skill revisions"]
                for r in activity
                if "Selected skill revisions"
                in r.get("evidence", {}).get("outputs", {})
            ),
            {},
        )
        if row.get("artifact") and not row["failed"]:
            download = await self.client.get(
                f"/api/sessions/{session_id}/files/artifacts/value.txt"
            )
            if download.status_code != 404:
                download.raise_for_status()
            row["artifact_verified"] = (
                download.is_success and download.text.strip() == row["expected"]
            )
        row["manual_actions"] = row["reuploads"]
        row["sandbox_ready_ms"] = next(
            (
                event.get("elapsed_ms")
                for event in activity
                if event["kind"] == "sandbox"
            ),
            None,
        )
        row["billed_vm_seconds"] = (
            None  # The API reports startup, not provider billing.
        )
        row["attachment_bytes"] = (
            sum(len(v.encode()) for v in current.values()) if not shared else 0
        )
        row["opened_bytes"] = sum(
            len(current[o["path"].removeprefix("sources/")].encode())
            for o in row["opened"]
            if o.get("sha256")
            and not o.get("reused")
            and o["path"].removeprefix("sources/") in current
        )
        row["usage"] = await self.usage(row)
        row["failure"] = None
        if failed:
            parse_failure = (
                complete_stream
                and len(errors) == 1
                and completion == "failed"
                and row.get("rlm_error") == "AdapterParseError"
            )
            row["failure"] = "model" if clean or parse_failure else "infrastructure"
        row["verdict"] = verdict(row)

    async def usage(self, row: dict) -> dict | None:
        """Read token usage once the trace is exported. Missing traces stay unknown."""
        trace_id = row["trace_id"]
        if self.tracker is None or trace_id is None:
            return None
        foreign = False
        for _ in range(10):
            try:
                trace = await asyncio.to_thread(self.tracker.get_trace, trace_id)
            except MlflowException:  # The exporter may not have flushed this trace yet.
                trace = None
            root = workspace_trace_root(trace) if trace is not None else None
            if root is not None:
                # Async export can expose spans before the turn's tags and session.
                foreign = (
                    trace.info.tags.get("fleet.run_id") != row["run_id"]
                    or trace.info.trace_metadata.get("mlflow.trace.session")
                    != row["session_id"]
                )
            if root is not None and not foreign:
                row["trace_verified"] = True
                if trace.info.tags.get("fleet.error.stage") == "rlm":
                    for span in trace.data.spans:
                        if span.parent_id is None and span.name == "fleet.turn":
                            row["rlm_error"] = span.attributes.get("error.type")
                            break
                row["trace_seconds"] = (root.end_time_ns - root.start_time_ns) / 1e9
                opens = [
                    s
                    for s in trace.data.spans
                    if s.name == "Tool.open_project_file" and s.outputs
                ]
                if opens:
                    row["first_open_seconds"] = (
                        min(s.end_time_ns for s in opens) - root.start_time_ns
                    ) / 1e9
                # The whole turn is billed, including routing and decision calls.
                _, model_calls = workspace_trace_usage(trace, root)
                return {**(trace.info.token_usage or {}), "model_calls": model_calls}
            await asyncio.sleep(3)
        if foreign:
            raise ValueError("Trace does not belong to this turn")
        return None


def summarize(rows, prices):
    summary = {}
    for arm in ("B", "C") if rows and "method" in rows[0] else ("A", "B"):
        chosen = [r for r in rows if r["arm"] == arm]
        complete = all(r["verdict"] not in ("scheduled", "running") for r in chosen)
        usages = [r.get("usage") or {} for r in chosen]
        metered = all(
            all(u.get(k) is not None for k in ("input_tokens", "output_tokens"))
            for u in usages
        )
        summary[arm] = {
            "scheduled": len(chosen),
            "complete": complete,
            "metered": metered,
            "verified": sum(r["verdict"] == "verified" for r in chosen),
            "awaiting_review": sum(r["verdict"] == "awaiting_review" for r in chosen),
            "missing_evidence": sum(r["verdict"] == "missing_evidence" for r in chosen),
            "failed": sum(r["verdict"] == "execution_failure" for r in chosen),
            "model_failures": sum(r.get("failure") == "model" for r in chosen),
            "verdicts": dict(Counter(r["verdict"] for r in chosen)),
            "halts": dict(Counter(r["halt"] for r in chosen if r.get("halt"))),
            "manual_actions": sum(r.get("manual_actions", 0) for r in chosen)
            if complete
            else None,
            "reuploads": sum(r.get("reuploads", 0) for r in chosen),
            "model_cost_usd": sum(
                u["input_tokens"] * prices[0] + u["output_tokens"] * prices[1]
                for u in usages
            )
            / 1e6
            if prices and metered
            else None,
        }
    return summary


def comparison(rows, families, seed):
    # Misses count as unverified. Unfinished, unreviewed or unmetered rows void the interval.
    if any(
        r.get("halt")
        or r["verdict"] in {"scheduled", "running", "awaiting_review", "blocked"}
        or not metered(r)
        for r in rows
    ):
        return None
    if (
        not all(
            arm["metered"] and arm["scheduled"] == 6
            for f in families.values()
            for arm in f.values()
        )
        or len(families) != 12
    ):
        return None
    differences = {
        name: (f["B"]["verified"] - f["A"]["verified"]) / 6
        for name, f in families.items()
    }
    rng = random.Random(seed)
    values = list(differences.values())
    samples = sorted(sum(rng.choices(values, k=12)) / 12 for _ in range(10000))
    return {
        "by_family": differences,
        "paired_difference": sum(values) / 12,
        "interval_95": [samples[249], samples[9749]],
    }


def run(args):
    prices = (
        (args.input_price, args.output_price) if args.input_price is not None else None
    )
    if args.method:
        suite, rows = "method", method_pair(*args.method, args.seed)
    elif args.study:
        suite, rows = "study", study(2, args.seed)
    elif args.smoke:
        suite, rows = "smoke", study(1, args.seed, smoke=True)
    else:
        selected = [f for f in FAMILIES if not args.family or f.name in args.family]
        suite, rows = "pilot", schedule(selected, args.repeats, args.seed)
    root = Path(__file__).resolve().parents[1]
    report = {
        "rows": rows,
        "live": args.live,
        "suite": suite,
        "prices": prices,
        "seed": args.seed,
        "commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True
        ).strip(),
        "digests": {
            str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in [
                Path(__file__).resolve(),
                DATASET / "cases.jsonl",
                DATASET / "fixtures.py",
                root / "backend/uv.lock",
                root / "scripts/diagnostics/project_cases.py",
                *sorted((root / "backend/src/fleet_rlm/http/turn").glob("*.py")),
                root / "backend/src/fleet_rlm/agent.py",
                root / "backend/eval_datasets/project_routing.jsonl",
                *sorted((root / "backend/src/fleet_rlm/rlm").glob("*.py")),
                *sorted((root / "backend/src/fleet_rlm/skills").glob("*.py")),
                root / "scripts/workflow_http.py",
                root / "scripts/workflow_evidence.py",
                *sorted((root / "backend/skills").glob("*/SKILL.md")),
            ]
        },
    }

    report["program_sha256"] = hashlib.sha256(
        json.dumps(report["digests"], sort_keys=True).encode()
    ).hexdigest()
    if args.review:
        raw, annotations = args.review
        report = json.loads(raw.read_text())
        rows = report["rows"]
        prices = prices if prices is not None else report.get("prices")
        report["prices"] = prices
        reviews = [json.loads(line) for line in annotations.read_text().splitlines()]
        by_run = {r["run_id"]: r for r in rows if r["verdict"] == "awaiting_review"}
        for review in reviews:
            row = by_run.pop(review.get("run_id"), None)
            if (
                row is None
                or not isinstance(review.get("supported"), bool)
                or not isinstance(review.get("unsupported_claims"), list)
            ):
                raise ValueError(
                    f"Expected one support review per awaiting run: {review.get('run_id')}"
                )
            row["review"] = review
            row["verdict"] = verdict(row)
    elif getattr(args, "resume", None):
        saved = json.loads(args.resume.read_text())
        keys = ("program_sha256", "commit", "suite", "seed")
        if not saved.get("live") or any(saved.get(k) != report[k] for k in keys):
            raise ValueError(
                "Resume needs a live report from the same program and suite"
            )
        if any(r.get("halt") in DISQUALIFYING for r in saved["rows"]):
            raise ValueError("A disclosure, overwrite or cache halt cannot be resumed")
        report = saved
        rows = report["rows"]
        for row in rows:
            if row["verdict"] == "running":  # Never rerun an interrupted attempt.
                row.update(
                    verdict="execution_failure",
                    error="Interrupted",
                    failure="infrastructure",
                )
        report.setdefault("resumed_from", []).append(str(args.resume))
        prices = prices if prices is not None else report.get("prices")
        report["prices"] = prices

    families = sorted({r["family"] for r in rows})

    def save():
        report["cost_coverage"] = (
            "blended token estimate only" if prices else "tokens only"
        )
        report["summary"] = summarize(rows, prices)
        report["families"] = {
            name: summarize([r for r in rows if r["family"] == name], prices)
            for name in families
        }
        if report.get("suite") == "study":
            report["comparison"] = comparison(rows, report["families"], report["seed"])
        temp = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=args.output.parent, delete=False
            ) as file:
                temp = Path(file.name)
                file.write(json.dumps(report, indent=2) + "\n")
            temp.replace(args.output)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    save()
    if not args.live:
        return report
    asyncio.run(execute(args, report, save))
    return report


async def execute(args, report, save):
    rows = report["rows"]
    settings = Settings()
    headers = {}
    if settings.api_bearer_token:
        headers["Authorization"] = (
            f"Bearer {settings.api_bearer_token.get_secret_value()}"
        )
    if not settings.mlflow_tracking_uri:
        raise ValueError("Live pilot requires MLflow")
    async with httpx.AsyncClient(
        base_url=args.url, headers=headers, timeout=180
    ) as client:
        pilot = Pilot(client, MlflowClient(settings.mlflow_tracking_uri))
        # Only an administrator can read the deployment status.
        admin_token = settings.provider_admin_token
        server = (
            await pilot.call(
                "GET",
                "/api/settings",
                headers={"Authorization": f"Bearer {admin_token.get_secret_value()}"}
                if admin_token
                else None,
            )
        ).json()
        status = server["status"]
        if status is None:
            raise ValueError(
                "Set FLEET_PROVIDER_ADMIN_TOKEN to the deployment's administrator token"
            )
        if (
            settings.mlflow_experiment.strip() in {"", "Default", DEFAULT_EXPERIMENT}
            or status["daytona_image"] != settings.daytona_image
            or status["mlflow_experiment"] != settings.mlflow_experiment
        ):
            raise ValueError(
                "Use a dedicated MLflow experiment and the server configured with it"
            )
        report.setdefault("servers", []).append(server)
        started = 0
        try:
            for row in rows:
                if row["verdict"] != "scheduled":
                    continue
                if args.limit and started >= args.limit:
                    print(
                        f"Stopped after {started} attempts. Resume from {args.output}."
                    )
                    break
                started += 1
                row["verdict"] = "running"
                save()
                try:
                    await pilot.follow_up(row)
                    row["eligible"] = eligible(row)
                except (Exception, asyncio.CancelledError) as error:
                    row.update(
                        error=type(error).__name__,
                        failure="infrastructure",
                    )
                    if row["verdict"] == "running":
                        row["verdict"] = "execution_failure"
                    raise
                finally:
                    reason = blocking(row)
                    if reason:
                        row["halt"] = reason
                        if reason in DISQUALIFYING:
                            row["verdict"] = "blocked"
                    save()
                # Ordinary misses stay in the denominator. Only blocking results stop the run.
                if reason:
                    raise RuntimeError(f"Run stopped ({reason}) at {row['attempt']}")
        finally:
            if not args.keep:
                pilot_failed = sys.exc_info()[0] is not None
                failures = []
                for session_id in pilot.sessions:
                    try:
                        await pilot.call("DELETE", f"/api/sessions/{session_id}")
                    except Exception as error:
                        failures.append(f"{session_id} ({type(error).__name__})")
                for project_id in pilot.projects:
                    path = f"/api/projects/{project_id}"
                    try:
                        revision = (await pilot.call("GET", path)).json()["revision"]
                        await pilot.call(
                            "PATCH",
                            path,
                            json={"archive": True, "expected_revision": revision},
                        )
                    except Exception as error:
                        failures.append(f"{project_id} ({type(error).__name__})")
                if failures:
                    message = "Pilot cleanup failed for " + ", ".join(failures)
                    if not pilot_failed:
                        raise RuntimeError(message)
                    print(message, file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=2, choices=range(1, 6))
    parser.add_argument(
        "--family", action="append", default=[], choices=[f.name for f in FAMILIES]
    )
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument(
        "--input-price", type=float, help="USD per million input tokens"
    )
    parser.add_argument(
        "--output-price", type=float, help="USD per million output tokens"
    )
    parser.add_argument(
        "--keep",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Keep sessions and projects for review (default). Use --no-keep for cleanup.",
    )
    suite = parser.add_mutually_exclusive_group()
    suite.add_argument(
        "--method",
        nargs=2,
        metavar=("FAMILY", "SKILL"),
        help="Separate disabled versus pinned Skill comparison",
    )
    suite.add_argument(
        "--study", action="store_true", help="Twelve-family qualification schedule"
    )
    suite.add_argument(
        "--smoke", action="store_true", help="Separate unscored synthetic pair"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--review", nargs=2, type=Path, metavar=("REPORT", "ANNOTATIONS"))
    mode.add_argument(
        "--live",
        action="store_true",
        help="Execute an approved isolated run. Default only writes the schedule.",
    )
    parser.add_argument(
        "--limit", type=int, help="Start at most this many scheduled attempts"
    )
    parser.add_argument(
        "--resume",
        type=Path,
        metavar="REPORT",
        help="Continue the scheduled rows of a stopped live report",
    )
    args = parser.parse_args()
    if (args.limit is not None or args.resume) and not args.live:
        parser.error("--limit and --resume require --live")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    if (args.study or args.method or args.smoke) and (args.family or args.repeats != 2):
        parser.error(
            "--family and custom repeats are only available for the original pilot"
        )
    if args.output.exists():
        parser.error("Choose a new report path to preserve earlier attempts")
    if (args.input_price is None) != (args.output_price is None):
        parser.error("Pass both token prices or neither")
    report = run(args)
    print(json.dumps(report["summary"], indent=2))


if __name__ == "__main__":
    main()
