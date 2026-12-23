"""Score persisted Fleet sessions and join them with benchmark controls."""

import argparse
import collections
import json
import os
import re
import statistics
from pathlib import Path

import httpx
from fleet_rlm.config import Settings
from long_context_control import exact_score
from mlflow import MlflowClient
from oolong_product import SERVING, trace_evidence


def read_lines(path):
    if path.exists():
        return list(map(json.loads, path.read_text().splitlines()))
    return []


def fleet_result(client, tracker, case, run, ledger):
    base = f"sessions/{run['session']}"
    messages = client.get(base + "/messages?limit=25").raise_for_status().json()
    users = [m for m in messages if m["role"] == "user"]
    assistant = [m for m in messages if m["role"] == "assistant"]
    if len(assistant) != 1:
        return None
    assert len(users) == 1
    prompt = "".join(p["text"] for p in users[0]["parts"] if p["type"] == "text")
    assert prompt.split("\n\n", 1)[-1] == case["question"]
    turn = assistant[0]
    details = next(
        (p["data"] for p in turn["parts"] if p["type"] == "data-turn-details"), {}
    )
    text = "".join(p["text"] for p in turn["parts"] if p["type"] == "text")
    meter = [
        r for r in ledger if r["session"] == run["session"] and r["run"] == turn["id"]
    ]
    terminal = next((r for r in meter if r["kind"] == "terminal"), None)
    if terminal is None:
        return None
    status, score = "scored", 0
    expected_files = {"files/" + f["name"]: f["sha256"] for f in case["files"]}
    if (
        terminal.get("id") != case["id"]
        or terminal.get("files") != expected_files
        or not str(terminal.get("model", "")).endswith("/gpt-6-luna")
        or terminal.get("effort") != "medium"
    ):
        status = "invalid_evidence"
    elif any(r["kind"] == "budget_exhausted" for r in meter):
        status = "budget_exhausted"
    elif details.get("completion") in {"error", "cancelled", "timeout", None}:
        status = details.get("completion") or "product_failure"
    else:
        try:
            candidate = re.fullmatch(
                r"```(?:json)?\s*(.*?)\s*```", text.strip(), re.DOTALL
            )
            score = exact_score(case, json.loads(candidate[1] if candidate else text))
        except (ValueError, TypeError, KeyError, AttributeError):
            status = "invalid_answer"
    serving = {}
    if url := details.get("trace_url"):
        serving = trace_evidence(tracker, url, run["session"], turn["id"])["serving"]
    return dict(
        run,
        arm="fleet",
        turn=turn["id"],
        answer=text,
        score=score,
        status=status,
        elapsed_ms=details.get("elapsed_ms"),
        details=details,
        serving=serving,
        row_coverage="unknown",
        requests=terminal["requests"],
        meter=meter,
    )


def usage_summary(rows):
    totals = collections.Counter()
    luna_cost = 0.0
    unpriced = 0
    for row in rows:
        calls = (
            (
                (entry["model"], entry["usage"])
                for entry in row["meter"]
                if entry["kind"] == "provider"
            )
            if row["arm"] == "fleet"
            else (("gpt-6-luna", usage) for usage in row["usage"])
        )
        for model, usage in calls:
            if not usage:
                totals["missing_usage"] += 1
                continue
            inputs = usage.get("prompt_tokens") or 0
            outputs = usage.get("completion_tokens") or 0
            cached = (usage.get("prompt_tokens_details") or {}).get(
                "cached_tokens", 0
            ) or 0
            totals["input_tokens"] += inputs
            totals["generated_tokens"] += outputs
            totals["cached_input_tokens"] += cached
            if model.split("/")[-1] != "gpt-6-luna":
                unpriced += 1
                continue
            long_input = inputs > 272000
            luna_cost += (
                ((inputs - cached) * 0.10 + cached * 0.01)
                * (2 if long_input else 1)
                / 1e6
            )
            luna_cost += outputs * 0.50 * (1.5 if long_input else 1) / 1e6
    return dict(
        totals,
        estimated_luna_cost_usd=round(luna_cost, 6),
        unpriced_auxiliary_calls=unpriced,
    )


def report(directory, url):
    manifest = json.loads((directory / "manifest.json").read_text())
    cases = {c["id"]: c for c in manifest["cases"]}
    runs = json.loads((directory / "ui-sessions.json").read_text())
    ledger = read_lines(directory / "fleet-meter.jsonl")
    results = read_lines(directory / "direct.jsonl") + read_lines(
        directory / "fixed.jsonl"
    )
    tracker = MlflowClient(tracking_uri=Settings().mlflow_tracking_uri)
    token = os.environ.get("FLEET_API_BEARER_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with httpx.Client(
        base_url=url.rstrip("/") + "/api/", headers=headers, timeout=30
    ) as client:
        for run in runs:
            result = fleet_result(client, tracker, cases[run["id"]], run, ledger)
            if result is not None:
                results.append(result)
    indexed = {(r["id"], r["repeat"], r["arm"]): r for r in results}
    assert len(indexed) == len(results)
    fleet_executions = [
        (r["session"], r["turn"]) for r in results if r["arm"] == "fleet"
    ]
    if len(set(fleet_executions)) != len(fleet_executions):
        raise ValueError("A Fleet turn cannot count toward more than one result")
    planned = {
        (case, repeat, arm)
        for case in cases
        for repeat in range(1, 2 if manifest["pilot"] else 3)
        for arm in ("fleet", "fixed", "direct")
    }
    missing = sorted(planned - indexed.keys())
    groups = {}
    for result in results:
        case = cases[result["id"]]
        for family in ("all", case["family"]):
            key = (case["target_tokens"], family, result["arm"])
            groups.setdefault(key, []).append(result)
    summaries = [
        {
            "tokens": size,
            "family": family,
            "arm": arm,
            "n": len(rows),
            "mean_score": statistics.mean(r["score"] for r in rows),
            "statuses": dict(collections.Counter(r["status"] for r in rows)),
            "requests": sum(r["requests"] for r in rows),
            "usage": usage_summary(rows),
            "median_ms": statistics.median(times)
            if (times := [r["elapsed_ms"] for r in rows if r["elapsed_ms"] is not None])
            else None,
        }
        for (size, family, arm), rows in sorted(groups.items())
    ]
    verdict = None
    incomplete_evidence = [
        r["turn"]
        for r in results
        if r["arm"] == "fleet"
        and (
            r["status"] == "invalid_evidence"
            or (
                r["status"] in {"scored", "invalid_answer"}
                and not all(r["serving"].get(name) for name in SERVING)
            )
        )
    ]
    if not missing and not incomplete_evidence and not manifest["pilot"]:
        largest = max(c["target_tokens"] for c in cases.values())
        beyond = [c for c in cases.values() if c["target_tokens"] == largest]

        def get(c, repeat, arm):
            return indexed[c["id"], repeat, arm]

        direct_rejected = all(
            get(c, r, "direct")["status"] == "input_limit"
            for c in beyond
            for r in (1, 2)
        )
        family_exact = {
            f: any(
                c["family"] == f
                and all(get(c, r, "fleet")["score"] == 1 for r in (1, 2))
                for c in beyond
            )
            for f in ("aggregation", "join")
        }
        gains = {
            c["id"]: statistics.mean(
                get(c, r, "fleet")["score"] - get(c, r, "fixed")["score"]
                for r in (1, 2)
            )
            for c in beyond
        }
        verdict = {
            "reach": direct_rejected and all(family_exact.values()),
            "direct_rejected": direct_rejected,
            "exact_by_family": family_exact,
            "fleet_minus_fixed_by_case": gains,
            "adaptive_score_gate": statistics.mean(gains.values()) > 0,
        }
    paired = []
    for case in cases.values():
        for repeat in range(1, 2 if manifest["pilot"] else 3):
            observed = {
                arm: indexed[case["id"], repeat, arm]
                for arm in ("fleet", "fixed", "direct")
                if (case["id"], repeat, arm) in indexed
            }
            paired.append(
                {
                    "id": case["id"],
                    "repeat": repeat,
                    "tokens": case["target_tokens"],
                    "family": case["family"],
                    "scores": {k: v["score"] for k, v in observed.items()},
                    "statuses": {k: v["status"] for k, v in observed.items()},
                }
            )
    output = {
        "cost_source": "https://developers.openai.com/api/docs/models/gpt-6-luna",
        "cost_scope": (
            "Published Luna prices applied to reported usage. "
            "Auxiliary models and Daytona excluded."
        ),
        "pilot": manifest["pilot"],
        "planned": len(planned),
        "missing": missing,
        "summaries": summaries,
        "verdict": verdict,
        "pairs": paired,
        "outcomes": results,
        "incomplete_serving_evidence": incomplete_evidence,
    }
    (directory / "report.json").write_text(json.dumps(output, indent=2) + "\n")
    print(f"{len(results)}/{len(planned)} outcomes; saved report.json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--url", default="http://127.0.0.1:8004")
    args = parser.parse_args()
    report(args.directory, args.url)
