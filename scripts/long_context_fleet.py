"""Serve the real FastAPI app with a benchmark-only outbound request meter."""

import argparse
import contextvars
import json
import os
import threading
from contextlib import contextmanager
from pathlib import Path

from long_context_control import Budget, BudgetExhausted, estimate_input


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--port", type=int, default=8004)
    args = parser.parse_args()
    cases = json.loads((args.directory / "manifest.json").read_text())["cases"]
    by_id = {c["id"]: c for c in cases}
    os.environ["FLEET_STALE_RUN_TIMEOUT_SECONDS"] = "1805"
    os.environ["FLEET_RLM_MAX_LLM_CALLS"] = "128"

    import dspy
    import uvicorn
    from dspy._vendor.lm15.transports import StdlibTransport
    from fleet_rlm.http import chat
    from fleet_rlm.http.turn import execution as turns

    dspy.configure_cache(enable_disk_cache=False, enable_memory_cache=False)
    active = contextvars.ContextVar("benchmark_meter", default=None)
    run_turn = chat._run_turn
    resolve = turns._interactive_models
    transport = StdlibTransport.stream
    run_workspace = turns.agent.run_workspace_task

    def append(record):
        with (args.directory / "fleet-meter.jsonl").open("a") as out:
            out.write(json.dumps(record) + "\n")

    async def metered_turn(request, runtime, turn, queue, background):
        prefix, _, question = turn.prompt.partition("\n\n")
        case = by_id.get(prefix.removeprefix("Benchmark case: ").split(".", 1)[0])
        if case is None and all(c["id"].startswith("pilot-") for c in cases):
            case = next((c for c in cases if c["question"] == question), None)
        if case is None or case["question"] != question:
            raise ValueError("This worker serves only the frozen benchmark questions")
        budget = Budget(case["corpus_tokens"])
        run_id = str(turn.run_id)
        evidence = {}
        scope = active.set(
            (str(turn.session_id), run_id, budget, threading.Lock(), evidence)
        )
        try:
            return await run_turn(request, runtime, turn, queue, background)
        finally:
            append(
                {
                    "kind": "terminal",
                    "id": case["id"],
                    "run": run_id,
                    "session": str(turn.session_id),
                    "requests": budget.requests,
                    "input_tokens": budget.input_tokens,
                    "output_tokens": budget.output_tokens,
                    "cached_tokens": budget.cached_tokens,
                    **evidence,
                }
            )
            active.reset(scope)

    async def metered_workspace(workspace):
        scope = active.get()
        if scope is not None:
            model = workspace.root_lm
            scope[4].update(
                files={
                    entry["path"]: entry["sha256"]
                    for entry in workspace.inputs.files_manifest
                },
                model=model.model,
                effort=model.kwargs.get("reasoning_effort"),
            )
        return await run_workspace(workspace)

    async def models(*values, **options):
        (root, label), sub = await resolve(*values, **options)
        if root.kwargs.get("reasoning_effort") != "medium":
            raise ValueError("Select medium effort in the frontend")

        def configured(model):
            if not model.model.endswith("/gpt-6-luna"):
                raise ValueError("Configure both Fleet chat models as GPT-6 Luna")
            lm = model.copy(reasoning_effort="medium", cache=False)
            lm.kwargs.pop("max_tokens", None)
            lm.kwargs["max_completion_tokens"] = 8192
            return lm

        return (configured(root), label), configured(sub)

    @contextmanager
    def metered_stream(self, request):
        scope = active.get()
        if scope is None or request.method != "POST" or not request.body:
            with transport(self, request) as response:
                yield response
            return
        session, run, budget, lock, _ = scope
        body = json.loads(request.body)
        model = body.get("model")
        if not model:
            with transport(self, request) as response:
                yield response
            return
        cap = (
            body.get("max_completion_tokens")
            or body.get("max_output_tokens")
            or body.get("max_tokens")
        )
        effort = body.get("reasoning_effort") or (body.get("reasoning") or {}).get(
            "effort"
        )
        if model.endswith("gpt-6-luna") and (cap != 8192 or effort != "medium"):
            raise ValueError("Luna settings differ from the frozen benchmark")
        if body.get("stream"):
            raise ValueError("The benchmark meter requires buffered model responses")
        estimate = estimate_input(body)
        reserve = cap or 128000
        with lock:
            try:
                budget.admit(estimate, reserve)
            except BudgetExhausted:
                append({"kind": "budget_exhausted", "run": run, "session": session})
                raise
            request_number = budget.requests
        with transport(self, request) as response:
            payload = response.read()
            try:
                raw = json.loads(payload).get("usage") or {}
            except ValueError:
                raw = {}
            usage = None
            if raw:
                details = raw.get("input_tokens_details") or raw.get(
                    "prompt_tokens_details"
                )
                usage = {
                    "prompt_tokens": raw.get("input_tokens", raw.get("prompt_tokens")),
                    "completion_tokens": raw.get(
                        "output_tokens", raw.get("completion_tokens")
                    ),
                    "prompt_tokens_details": details,
                }
            with lock:
                append(
                    {
                        "kind": "provider",
                        "run": run,
                        "session": session,
                        "request": request_number,
                        "model": model,
                        "effort": effort,
                        "cap": cap,
                        "status": response.status,
                        "usage": usage,
                    }
                )
                try:
                    budget.reconcile(estimate, usage, reserve)
                except BudgetExhausted:
                    append({"kind": "budget_exhausted", "run": run, "session": session})
                    raise

            class Buffered:
                def read(self):
                    return payload

                def __getattr__(self, name):
                    return getattr(response, name)

            yield Buffered()

    chat._run_turn = metered_turn
    turns.agent.run_workspace_task = metered_workspace
    turns._interactive_models = models
    StdlibTransport.stream = metered_stream
    uvicorn.run("fleet_rlm.api:app", host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
