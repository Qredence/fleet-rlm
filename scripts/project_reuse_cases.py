"""Compare manual reattachment with project reuse through the live Fleet HTTP workflow.

Arm A uploads the source into every follow-up session. Arm B saves it to a project once,
then starts each follow-up in a fresh project session with no upload. Both arms share the
program, skills and model. Setup is reported apart from follow-ups, and repeats reuse one
project per family, so they are not independent projects.
"""

import argparse
import asyncio
import json
import random
import re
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


def passes(answer: str, expected: str) -> bool:
    """Accept the requested value alone on the first or last line, ignoring Markdown."""
    lines = [
        re.sub(r"[`*\s]", "", line).rstrip(".") for line in answer.strip().splitlines()
    ]
    return bool(lines) and expected.lower() in {lines[0].lower(), lines[-1].lower()}


class Pilot:
    def __init__(self, client: httpx.AsyncClient, tracker: MlflowClient | None):
        self.client = client
        self.tracker = tracker
        self.sessions: list[str] = []

    async def call(self, method: str, path: str, **kwargs) -> httpx.Response:
        response = await self.client.request(method, path, **kwargs)
        response.raise_for_status()
        return response

    async def session(self, label: str, project_id: str | None = None) -> str:
        body = {"title": label, **({"project_id": project_id} if project_id else {})}
        session_id = (await self.call("POST", "/api/sessions", json=body)).json()["id"]
        self.sessions.append(session_id)
        return session_id

    async def upload(self, session_id: str, family: Family) -> dict:
        files = {"file": (family.filename, family.content.encode())}
        return (
            await self.call("POST", f"/api/sessions/{session_id}/files", files=files)
        ).json()

    async def setup(self, family: Family, tag: str) -> dict:
        """Create the family's project and save its source once (counted as setup)."""
        started = time.monotonic()
        project = (
            await self.call(
                "POST", "/api/projects", json={"name": f"Pilot {tag} {family.name}"}
            )
        ).json()
        session_id = await self.session(
            f"Pilot {tag} {family.name} setup", project["id"]
        )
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
            await self.call("POST", f"/api/projects/{project['id']}/files", json=save)
        ).json()
        return {
            "family": family.name,
            "project": project,
            "file_id": saved["id"],
            "manual_actions": 2,  # One upload and one reviewed save.
            "seconds": time.monotonic() - started,
        }

    async def follow_up(
        self, arm: str, family: Family, question: str, project: dict | None
    ):
        label = f"Pilot {arm} {family.name}"
        session_id = await self.session(label, project["id"] if project else None)
        manual = 0
        if arm == "A":
            await self.upload(session_id, family)
            manual = 1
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
        answer = (
            message_text(messages[-1]) if messages[-1]["role"] == "assistant" else ""
        )
        activity = [
            frame["data"] for frame in frames if frame["type"] == "data-run-activity"
        ]
        opened = [
            row
            for row in activity
            if row.get("kind") == "project_file"
            and row.get("status") == "completed"
            and row.get("path") == f"sources/{family.filename}"
        ]
        details = next(
            (frame["data"] for frame in frames if frame["type"] == "data-turn-details"),
            {},
        )
        return {
            "arm": arm,
            "family": family.name,
            "prompt": prompt,
            "answer": answer,
            "failed": not response.is_success
            or bool(errors)
            or "[DONE]" not in response.text,
            "errors": errors,
            "manual_actions": manual,
            "reuploads": manual,
            "opened_project_versions": [row.get("revision") for row in opened],
            "historical_open": any(row.get("historical") for row in opened),
            "seconds": time.monotonic() - started,
            "completion": details.get("completion"),
            "trace_id": (
                match := re.search(
                    r"traceId=(tr-[a-f0-9]{32})", details.get("trace_url") or ""
                )
            )
            and match[1],
        }

    async def usage(self, trace_id: str | None) -> dict | None:
        """Read token usage once the trace is exported. Missing traces stay unknown."""
        if self.tracker is None or trace_id is None:
            return None
        for _ in range(10):
            try:
                trace = await asyncio.to_thread(self.tracker.get_trace, trace_id)
            except MlflowException:  # The exporter may not have flushed this trace yet.
                trace = None
            root = workspace_trace_root(trace) if trace is not None else None
            if root is not None:
                # The whole turn is billed, including routing and decision calls.
                _, model_calls = workspace_trace_usage(trace, root)
                return {**(trace.info.token_usage or {}), "model_calls": model_calls}
            await asyncio.sleep(3)
        return None


def summarize(
    rows: list[dict], setups: list[dict], prices: tuple[float, float] | None
) -> dict:
    def cost(row: dict) -> float | None:
        usage = row["usage"]
        if prices is None or not usage or "input_tokens" not in usage:
            return None
        return (
            usage["input_tokens"] * prices[0] + usage["output_tokens"] * prices[1]
        ) / 1e6

    summary: dict = {"setup": setups, "families": {}}
    for family in sorted({row["family"] for row in rows}):
        arms = {}
        for arm in ("A", "B"):
            chosen = [
                row for row in rows if row["family"] == family and row["arm"] == arm
            ]
            costs = [value for row in chosen if (value := cost(row)) is not None]
            arms[arm] = {
                "follow_ups": len(chosen),
                "verified": sum(row["passed"] for row in chosen),
                "failed": sum(row["failed"] for row in chosen),
                "missing_evidence": sum(row["missing_evidence"] for row in chosen),
                "manual_actions": sum(row["manual_actions"] for row in chosen),
                "reuploads": sum(row["reuploads"] for row in chosen),
                "seconds": round(sum(row["seconds"] for row in chosen), 1),
                "cost": round(sum(costs), 4) if costs else None,
            }
        arms["verified_difference_b_minus_a"] = (
            arms["B"]["verified"] - arms["A"]["verified"]
        )
        summary["families"][family] = arms
    return summary


async def run(args: argparse.Namespace) -> dict:
    settings = Settings()
    headers = {}
    if settings.api_bearer_token:
        headers["Authorization"] = (
            f"Bearer {settings.api_bearer_token.get_secret_value()}"
        )
    tracker = (
        MlflowClient(settings.mlflow_tracking_uri)
        if settings.mlflow_tracking_uri
        else None
    )
    families = [family for family in FAMILIES if family.name in args.family] or list(
        FAMILIES
    )
    tag, order = uuid4().hex[:6], random.Random(args.seed)
    rows: list[dict] = []
    async with httpx.AsyncClient(
        base_url=args.url, headers=headers, timeout=180
    ) as client:
        pilot = Pilot(client, tracker)
        try:
            setups = [await pilot.setup(family, tag) for family in families]
            for family, setup in zip(families, setups, strict=True):
                for repeat in range(args.repeats):
                    for question, expected in family.follow_ups:
                        arms = ["A", "B"]
                        order.shuffle(arms)  # Interleave arms so drift affects both.
                        for arm in arms:
                            project = setup["project"] if arm == "B" else None
                            row = await pilot.follow_up(arm, family, question, project)
                            row["repeat"], row["expected"] = repeat, expected
                            row["passed"] = not row["failed"] and passes(
                                row["answer"], expected
                            )
                            # B must show the project version it read. A has no project.
                            row["missing_evidence"] = (
                                arm == "B"
                                and row["passed"]
                                and not row["opened_project_versions"]
                            )
                            rows.append(row)
                            args.output.write_text(
                                json.dumps({"rows": rows}, indent=2) + "\n"
                            )
                            print(
                                arm,
                                family.name,
                                repeat,
                                row["passed"],
                                row["answer"][:60],
                            )
            for row in rows:
                row["usage"] = await pilot.usage(row["trace_id"])
        finally:
            if not args.keep:
                for session_id in pilot.sessions:
                    await client.delete(f"/api/sessions/{session_id}")
    prices = (
        (args.input_price, args.output_price) if args.input_price is not None else None
    )
    for setup in setups:
        setup["project"] = setup["project"]["id"]
    return {"rows": rows, "summary": summarize(rows, setups, prices)}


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
    args = parser.parse_args()
    if (args.input_price is None) != (args.output_price is None):
        parser.error("Pass both token prices or neither")
    report = asyncio.run(run(args))
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report["summary"], indent=2))


if __name__ == "__main__":
    main()
