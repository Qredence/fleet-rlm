"""Plan paired Fleet follow-ups offline. --live uses an isolated server with tracing.

Each attempt gets a fresh project. Only B publishes the source. Provisioning
is measured separately from the one user attachment per family.
"""

import argparse
import asyncio
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import httpx
from fleet_rlm.config import Settings
from mlflow import MlflowClient
from mlflow.exceptions import MlflowException
from workflow_evidence import workspace_trace_root, workspace_trace_usage
from workflow_http import chat_frames, chat_payload, message_text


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
                        dict(
                            attempt=f"{family.name}-{number}-{repeat}-{arm}",
                            family=family.name,
                            repeat=repeat,
                            arm=arm,
                            question=question,
                            expected=expected,
                            sha256=hashlib.sha256(family.content.encode()).hexdigest(),
                            verdict="scheduled",
                        )
                    )
    return rows


def verdict(row):
    if row["failed"]:
        return "execution_failure"
    if not row.get("project_id"):
        return "missing_evidence"
    if row["arm"] == "B":
        if row["source"]["project_id"] != row["project_id"]:
            return "incorrect_evidence"
        opened = row["opened"]
        if not opened:
            return "missing_evidence"
        if any(
            o.get("historical") is not False
            or any(o.get(k) != v for k, v in row["source"].items())
            for o in opened
        ):
            return "incorrect_evidence"
        if not any(o.get("sha256") for o in opened):
            return "missing_evidence"
        if any(o.get("sha256", row["sha256"]) != row["sha256"] for o in opened):
            return "incorrect_evidence"
    elif row["opened"] or row["upload_sha256"] != row["sha256"]:
        return "incorrect_evidence"
    if not row.get("run_id") or not row.get("trace_id") or not row.get("actions"):
        return "missing_evidence"
    if not row.get("trace_verified") or not row.get("submitted"):
        return "missing_evidence"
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


def eligible(row):
    usage = row.get("usage") or {}
    models = row.get("models")
    return (
        bool(row.get("submitted"))
        and all(usage.get(k) is not None for k in ("input_tokens", "output_tokens"))
        and bool(models)
        and not any(m["cached"] for m in models)
    )


def metrics(activity):
    # The stream sends multiple updates per id. Count only the last state.
    events = list({r["id"]: r for r in activity}.values())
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
    return dict(
        opened=opened,
        discovery=[
            {k: r.get(k) for k in ("kind", "status", "reused", "elapsed_ms")}
            for r in events
            if r["kind"].startswith("project_")
        ],
        models=[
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
        parses=[
            (r["status"], r.get("error")) for r in events if r["kind"] == "output_parse"
        ],
    )


class Pilot:
    def __init__(self, client: httpx.AsyncClient, tracker: MlflowClient | None):
        self.client = client
        self.tracker = tracker
        self.sessions: list[str] = []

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

    async def upload(self, session_id: str, family: Family) -> dict:
        files = {"file": (family.filename, family.content.encode())}
        record = (
            await self.call("POST", f"/api/sessions/{session_id}/files", files=files)
        ).json()
        if record["sha256"] != hashlib.sha256(family.content.encode()).hexdigest():
            raise ValueError("Fixture upload mismatch")
        return record

    async def publish(self, family: Family, project_id: str) -> dict:
        session_id = await self.session(f"Pilot {family.name} setup", project_id)
        record = await self.upload(session_id, family)
        save = {
            "request_id": str(uuid4()),
            "path": f"sources/{family.filename}",
            "expected_file_id": None,
            "source": {
                "kind": "file",
                "session_id": session_id,
                "sha256": record["sha256"],
                "file_id": record["id"],
                "version": record["version"],
            },
        }
        saved = (
            await self.call("POST", f"/api/projects/{project_id}/files", json=save)
        ).json()
        if (
            saved["project_id"] != project_id
            or saved["revision"] != 1
            or saved["sha256"] != record["sha256"]
            or saved["path"] != save["path"]
        ):
            raise ValueError("Fixture publication mismatch")
        return dict(
            project_id=project_id, file_id=saved["id"], revision=1, path=save["path"]
        )

    async def follow_up(self, row, family):
        started = time.monotonic()
        shared = row["arm"] == "B"
        name = f"Pilot {row['attempt']}-{uuid4().hex[:8]}"
        project = (await self.call("POST", "/api/projects", json={"name": name})).json()
        row["project_id"] = project["id"]
        if shared:
            row["source"] = await self.publish(family, project["id"])
        session_id = await self.session(row["attempt"], project["id"])
        row["session_id"] = session_id
        if not shared:
            row["upload_sha256"] = (await self.upload(session_id, family))["sha256"]
        row.update(setup_seconds=time.monotonic() - started, reuploads=int(not shared))
        question = row["question"]
        prompt = f"Use {family.filename}. {question}"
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
        activity = [p["data"] for p in parts if p["type"] == "data-run-activity"]
        details = next(
            (p["data"] for p in parts if p["type"] == "data-turn-details"), {}
        )
        match = re.search(r"traceId=(tr-[a-f0-9]{32})", details.get("trace_url") or "")
        row.update(
            **metrics(activity),
            run_id=saved.get("id"),
            errors=errors,
            answer=message_text(saved) if saved else "",
            seconds=time.monotonic() - started,
            failed=not response.is_success
            or not any(
                f["type"] == "finish" and f.get("finishReason") == "stop"
                for f in frames
            )
            or bool(errors)
            or not saved
            or not response.text.rstrip().endswith("data: [DONE]")
            or details.get("completion") != "submit",
            actions=details.get("root_actions"),
            completion=details.get("completion"),
            trace_id=match[1] if match else None,
        )
        cells = [p for p in parts if p["type"] == "tool-python_exec"]
        row["python_errors"] = sum(p["state"] == "output-error" for p in cells)
        row["submitted"] = any(p["type"] == "data-python-submission" for p in parts)
        row["skills"] = [
            s["name"]
            for p in parts
            if p["type"] == "data-skills"
            for s in p["data"]["skills"]
        ]
        row["source_bytes"] = len(family.content.encode())
        row["manual_actions"] = row["reuploads"]
        row["usage"] = await self.usage(row)
        row["verdict"] = verdict(row)

    async def usage(self, row: dict) -> dict | None:
        """Read token usage once the trace is exported. Missing traces stay unknown."""
        trace_id = row["trace_id"]
        if self.tracker is None or trace_id is None:
            return None
        for _ in range(10):
            try:
                trace = await asyncio.to_thread(self.tracker.get_trace, trace_id)
            except MlflowException:  # The exporter may not have flushed this trace yet.
                trace = None
            root = workspace_trace_root(trace) if trace is not None else None
            if root is not None:
                if (
                    trace.info.tags.get("fleet.run_id") != row["run_id"]
                    or trace.info.trace_metadata.get("mlflow.trace.session")
                    != row["session_id"]
                ):
                    raise ValueError("Trace does not belong to this turn")
                row["trace_verified"] = True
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
        return None


def summarize(rows, prices):
    summary = {}
    for arm in ("A", "B"):
        chosen = [r for r in rows if r["arm"] == arm]
        complete = all(r["verdict"] not in ("scheduled", "running") for r in chosen)
        usages = [r.get("usage") or {} for r in chosen]
        metered = all(
            all(u.get(k) is not None for k in ("input_tokens", "output_tokens"))
            for u in usages
        )
        summary[arm] = dict(
            scheduled=len(chosen),
            complete=complete,
            metered=metered,
            verified=sum(r["verdict"] == "verified" for r in chosen),
            awaiting_review=sum(r["verdict"] == "awaiting_review" for r in chosen),
            missing_evidence=sum(r["verdict"] == "missing_evidence" for r in chosen),
            failed=sum(r["verdict"] == "execution_failure" for r in chosen),
            manual_actions=sum(r.get("manual_actions", 0) for r in chosen)
            if complete
            else None,
            reuploads=sum(r.get("reuploads", 0) for r in chosen),
            model_cost_usd=sum(
                u["input_tokens"] * prices[0] + u["output_tokens"] * prices[1]
                for u in usages
            )
            / 1e6
            if prices and metered
            else None,
        )
    return summary


def run(args):
    families = {f.name: f for f in FAMILIES if not args.family or f.name in args.family}
    rows = schedule(families.values(), args.repeats, args.seed)
    prices = (
        (args.input_price, args.output_price) if args.input_price is not None else None
    )
    root = Path(__file__).resolve().parents[1]
    report = dict(
        rows=rows,
        live=args.live,
        prices=prices,
        seed=args.seed,
        commit=subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True
        ).strip(),
        digests={
            str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in [
                Path(__file__).resolve(),
                root / "backend/uv.lock",
                root / "scripts/diagnostics/project_cases.py",
                root / "scripts/diagnostics/project_replay.py",
                root / "backend/src/fleet_rlm/http/turn_workspace.py",
                root / "backend/eval_datasets/project_routing.jsonl",
                root / "backend/src/fleet_rlm/rlm.py",
                root / "backend/src/fleet_rlm/skills.py",
                *sorted((root / "backend/skills").glob("*/SKILL.md")),
            ]
        },
    )

    if args.review:
        raw, annotations = args.review
        report = json.loads(raw.read_text())
        rows = report["rows"]
        prices = prices if prices is not None else report.get("prices")
        report["prices"] = prices
        families = {r["family"]: None for r in rows}
        reviews = [json.loads(line) for line in annotations.read_text().splitlines()]
        by_run = {r["run_id"]: r for r in rows if r["verdict"] == "awaiting_review"}
        for review in reviews:
            row = by_run.pop(review["run_id"])
            row["review"] = review
            row["verdict"] = verdict(row)

    def save():
        report["summary"] = summarize(rows, prices)
        report["families"] = {
            name: summarize([r for r in rows if r["family"] == name], prices)
            for name in families
        }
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
    asyncio.run(execute(args, rows, families, save))
    return report


async def execute(args, rows, families, save):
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
        try:
            for row in rows:
                row["verdict"] = "running"
                save()
                try:
                    await pilot.follow_up(row, families[row["family"]])
                    row["eligible"] = eligible(row)
                except (Exception, asyncio.CancelledError) as error:
                    row["error"] = type(error).__name__
                    if row["verdict"] == "running":
                        row["verdict"] = "execution_failure"
                    raise
                finally:
                    save()
                if row["verdict"] != "awaiting_review" or not row["eligible"]:
                    raise RuntimeError(f"Pilot stopped for review at {row['attempt']}")
                print(f"Review run {row['run_id']} in {args.output} before continuing.")
                review = json.loads(input("Paste the independent review JSON: "))
                if (
                    review["run_id"] != row["run_id"]
                    or not isinstance(review.get("supported"), bool)
                    or not isinstance(review.get("unsupported_claims"), list)
                ):
                    raise ValueError("Expected a support review for the current run")
                row["review"] = review
                row["verdict"] = verdict(row)
                save()
                if row["verdict"] != "verified":
                    raise RuntimeError(f"Pilot stopped for review at {row['attempt']}")
        finally:
            if not args.keep:
                pilot_failed = sys.exc_info()[0] is not None
                failures = []
                for session_id in pilot.sessions:
                    try:
                        await pilot.call("DELETE", f"/api/sessions/{session_id}")
                    except Exception as error:
                        failures.append(f"{session_id} ({type(error).__name__})")
                if failures:
                    message = "Pilot session cleanup failed for " + ", ".join(failures)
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
        "--keep", action="store_true", help="Keep pilot sessions for review"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--review", nargs=2, type=Path, metavar=("REPORT", "ANNOTATIONS"))
    mode.add_argument(
        "--live",
        action="store_true",
        help="Execute an approved isolated run. Default only writes the schedule.",
    )
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new report path to preserve earlier attempts")
    if (args.input_price is None) != (args.output_price is None):
        parser.error("Pass both token prices or neither")
    report = run(args)
    print(json.dumps(report["summary"], indent=2))


if __name__ == "__main__":
    main()
