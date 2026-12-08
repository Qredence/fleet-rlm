"""Run the pinned OOLONG comparison through Fleet's public chat endpoints."""

import asyncio
import hashlib
import json
import os
import time
from statistics import median

import httpx
from fleet_rlm.config import Settings
from mlflow import MlflowClient
from mlflow.exceptions import MlflowException
from oolong_cases import FILE, REVISION, ROW_IDS, freeze, score_answer
from workflow_http import chat_frames, chat_payload, message_text

MODEL = "gpt-6-luna"
SERVING = ("fleet.turn", "fleet.workspace.hydrate", "fleet.rlm.run")


def verify_setup(files, digest, model, selected, effort="none"):
    if not any(f["path"] == f"files/{FILE}" and f["sha256"] == digest for f in files):
        raise ValueError("Committed context hash mismatch")
    if model["id"] != selected or model.get("effort") != effort:
        raise ValueError("Active model or effort mismatch")


def summarize(results):
    groups = {}
    for group in ("all", "numeric", "categorical"):
        rows = [
            r
            for r in results
            if "score" in r
            and (group == "all" or isinstance(r["gold"], int) == (group == "numeric"))
        ]
        groups[group] = {
            "scored": len(rows),
            "exact": sum(r["exact"] for r in rows),
            "mean": sum(r["score"] for r in rows) / len(rows) if rows else None,
            "median_ms": median(r["elapsed_ms"] for r in rows) if rows else None,
        }
    return groups


def trace_evidence(tracker, trace_url, session, turn):
    trace = tracker.get_trace(trace_url.rsplit("traceId=", 1)[1])
    if (
        trace.info.tags.get("fleet.run_id") != turn
        or trace.info.tags.get("fleet.trace.kind") != "turn"
        or trace.info.trace_metadata.get("mlflow.trace.session") != session
    ):
        raise ValueError("MLflow trace does not belong to the persisted turn")
    names = [span.name for span in trace.data.spans]
    spans = [s for s in trace.data.spans if s.name == "LM.__call__"]
    hits = sum(s.attributes.get("fleet.model.cache_hit") is True for s in spans)
    usage = sum(s.attributes.get("fleet.model.usage_reported") is True for s in spans)
    return {
        "serving": {name: name in names for name in SERVING},
        "daytona_actions": names.count("daytona.python.execute"),
        "model_calls": dict(
            observed=len(spans),
            cache_hits=hits,
            provider_usage_reported=usage,
            unresolved=len(spans) - hits - usage,
        ),
    }


async def fleet_case(client, tracker, row, repeat, selected, effort="none"):
    result = {
        "gold": row["gold"],
        "input_sha256": row["context_sha256"],
        "row_coverage": "unknown",
    }

    async def request(method, path, **kwargs):
        return (await client.request(method, path, **kwargs)).raise_for_status().json()

    try:
        session = await request(
            "POST", "/api/sessions", json={"title": f"OOLONG {row['id']} / {repeat}"}
        )
        result["session"] = session["id"]
        path = f"/api/sessions/{session['id']}"
        context = row["context"].encode()
        digest = hashlib.sha256(context).hexdigest()
        if digest != row["context_sha256"]:
            raise ValueError("Frozen context hash mismatch")
        await request(
            "PATCH",
            path,
            json={
                "model_override": selected,
                "reasoning_override": {"model": selected, "effort": effort},
            },
        )
        await request("POST", f"{path}/files", files={"file": (FILE, context)})
        files = await request("GET", f"{path}/files")
        result["model"] = await request("GET", f"{path}/chat-model")
        verify_setup(files, digest, result["model"], selected, effort)
    except (httpx.HTTPError, ValueError) as error:
        return dict(result, status="setup_error", error=str(error))

    started = time.monotonic()
    stage = "chat request"
    prompt = f"Use the supplied file files/{FILE} as the context.\n\n{row['question']}"
    try:
        response = await client.post(f"{path}/chat", json=chat_payload(prompt))
        result["http_status"] = response.status_code
        response.raise_for_status()
        frames = chat_frames(response.text)
        errors = [
            frame.get("errorText") for frame in frames if frame["type"] == "error"
        ]
        stage = "terminal persistence"
        messages = await request("GET", f"{path}/messages")
        assistant = next(
            (msg for msg in reversed(messages) if msg["role"] == "assistant"), {}
        )
        parts = assistant.get("parts", [])
        details = next(
            (p["data"] for p in parts if p["type"] == "data-turn-details"), {}
        )
        if not details and not errors and "[DONE]" not in response.text:
            return dict(result, status="interrupted", stage=stage)
        result.update(
            turn=assistant.get("id"),
            details=details,
            errors=errors,
            elapsed_ms=round((time.monotonic() - started) * 1000),
        )
        answer = message_text({"parts": parts})
        result["answer"] = answer
        if (
            not details
            or not answer
            or errors
            or details.get("completion") in {"error", "cancelled", "timeout"}
        ):
            result.update(status="product_failure", stage=stage, exact=False, score=0)
        else:
            parsed, exact, score = score_answer(answer, row["gold"])
            result.update(status="scored", parsed=parsed, exact=exact, score=score)
    except httpx.HTTPStatusError as error:
        return dict(
            result,
            status="product_failure",
            stage=stage,
            error=str(error),
            elapsed_ms=round((time.monotonic() - started) * 1000),
            exact=False,
            score=0,
        )
    except (httpx.RequestError, ValueError) as error:
        return dict(result, status="interrupted", stage=stage, error=str(error))

    if result["turn"]:
        result["sub_lm_queries"] = details.get("sub_lm_queries")
        if details.get("trace_url"):
            # MLflow can expose spans before the session and turn tags arrive.
            for attempt in range(16):
                try:
                    result.update(
                        await asyncio.to_thread(
                            trace_evidence,
                            tracker,
                            details["trace_url"],
                            result["session"],
                            result["turn"],
                        )
                    )
                    break
                except (ValueError, MlflowException) as error:
                    if attempt == 15:
                        result["trace_error"] = str(error)
                    else:
                        await asyncio.sleep(2)
        try:
            result["trace"] = await request(
                "GET", f"{path}/runs/{result['turn']}/trace"
            )
        except httpx.HTTPError as error:
            result["trace_summary_error"] = str(error)
    return result


async def direct_case(client, row, effort="none"):
    started = time.monotonic()
    result = {"gold": row["gold"], "input_sha256": row["context_sha256"], "requests": 1}
    try:
        response = await client.post(
            "chat/completions",
            json={
                "model": MODEL,
                "reasoning_effort": effort,
                "max_completion_tokens": 8192 if effort == "medium" else 2048,
                "messages": [
                    {"role": "user", "content": row["context"] + "\n" + row["question"]}
                ],
            },
        )
        data = response.raise_for_status().json()
        model = data["model"]
        if model != MODEL and not model.startswith(f"{MODEL}-"):
            raise ValueError("Provider did not confirm GPT-6 Luna")
        answer = data["choices"][0]["message"]["content"] or ""
        parsed, exact, score = score_answer(answer, row["gold"])
        result.update(
            status="scored",
            model=model,
            answer=answer,
            usage=data.get("usage"),
            parsed=parsed,
            exact=exact,
            score=score,
        )
    except httpx.HTTPStatusError as error:
        result.update(status="provider_failure", error=str(error), exact=False, score=0)
    except (httpx.RequestError, ValueError) as error:
        result.update(status="interrupted", error=str(error))
    return dict(result, elapsed_ms=round((time.monotonic() - started) * 1000))


async def run(url, output, repeats, ids, effort="none"):
    if set(ids) - ROW_IDS:
        raise ValueError("Select IDs from the pinned OOLONG validation cases")
    settings = Settings()
    if not settings.mlflow_tracking_uri:
        raise ValueError("Configure Fleet's MLflow tracking URI for serving traces")
    tracker = MlflowClient(tracking_uri=settings.mlflow_tracking_uri)
    headers = (
        {"Authorization": f"Bearer {settings.api_bearer_token.get_secret_value()}"}
        if settings.api_bearer_token
        else {}
    )
    direct_headers = {"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"]}
    rows = [row for row in freeze() if not ids or row["id"] in ids]
    output.mkdir(parents=True, exist_ok=True)
    report_path = output / "oolong-product.json"
    if report_path.exists():
        raise ValueError("Choose a fresh output directory for this OOLONG run")
    report = dict(
        revision=REVISION,
        fleet_surface="FastAPI",
        fleet_input="workspace file",
        direct_input="inline",
        effort=effort,
        pairs=[],
    )
    async with (
        httpx.AsyncClient(base_url=url, headers=headers, timeout=960) as fleet,
        httpx.AsyncClient(
            base_url="https://api.openai.com/v1/", headers=direct_headers, timeout=180
        ) as direct,
    ):
        catalog = (await fleet.get("/api/models")).raise_for_status().json()
        selected = catalog.get("workspace_default")
        if not selected or not selected.endswith("/" + MODEL):
            raise ValueError(
                "Set the app workspace default to GPT-6 Luna for this comparison"
            )
        for row in rows:
            for repeat in range(1, repeats + 1):
                fleet_result = await fleet_case(
                    fleet, tracker, row, repeat, selected, effort
                )
                pair = dict(id=row["id"], repeat=repeat, fleet=fleet_result)
                if fleet_result["status"] != "setup_error":
                    pair["direct"] = await direct_case(direct, row, effort)
                report["pairs"].append(pair)
                report["summary"] = {
                    arm: summarize([p[arm] for p in report["pairs"] if arm in p])
                    for arm in ("fleet", "direct")
                }
                report_path.write_text(json.dumps(report, indent=2) + "\n")
                print(row["id"], repeat, fleet_result["status"], flush=True)
    return all(
        "score" in p.get("direct", {})
        and (
            p["fleet"]["status"] == "product_failure"
            or all(p["fleet"].get("serving", {}).get(name) for name in SERVING)
        )
        for p in report["pairs"]
    )
