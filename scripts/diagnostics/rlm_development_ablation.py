"""Run the challenge development ablation with native DSPy and metered providers."""

import argparse
import hashlib
import json
import math
import os
import runpy
import threading
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from random import Random
from statistics import median

import dspy
import httpx
import mlflow
from dspy.teleprompt.gepa import InstructionProposer
from fleet_rlm import interpreter, optimize
from fleet_rlm.config import Settings
from fleet_rlm.eval_metrics import RlmCaseOutcome, load_strict_json, rlm_metric
from fleet_rlm.opt_spec import RlmIncumbent, canonical_json_sha256
from gepa.utils.stop_condition import MaxMetricCallsStopper

FIXTURES = (
    Path(__file__).resolve().parents[2]
    / "backend/eval_datasets/challenge-v1/fixtures.py"
)
INCUMBENT = "77b8d0ee803d2224f4dde2efb730362a0199270fb2260ad10372a8d806c63c37"
IMAGE = "img_XSbA7y61h3b7aSCqEHaknT"
LUNA = "gpt-6-luna"
REFLECTION = "deepseek/deepseek-v4-flash"
ACTION = "rlm.generate_action"
CAP = 25.0
# Two times the highest listed regional base rate, at the image's boot limits.
SANDBOX_CEILING = 1.50
GUIDANCE = (
    "When aggregating records that contain superseded statements, isolate the authoritative "
    "clause before classifying each record. Test the rule against contrasting examples, including "
    "negations. Reconcile parsed and unclassified row counts against the entire source. Compute "
    "the last matching identifier in file order. For JSON answers, serialize the computed object "
    "and check its required fields before submitting the JSON string."
)
TRAIN = tuple(f"train:long-context:{i}" for i in range(3))
LONG = tuple(
    f"{split}:long-context:{i}" for split in ("val", "fresh") for i in range(3)
)
WORKSPACE = tuple(f"val:workspace:{i}" for i in range(3))


def cases():
    fixture = runpy.run_path(str(FIXTURES))["development_case"]
    result = {}
    for case_id in (*TRAIN, *LONG, *WORKSPACE):
        split, family, _ = case_id.split(":")
        files, task, verifier = fixture(case_id)
        result[case_id] = dspy.Example(
            case_id=case_id,
            family=family,
            split="val" if split == "fresh" else split,
            lineage=f"fleet-challenge-v1:{case_id}",
            task=task,
            verifier=verifier,
            answer="",
            input_files=files,
            files_manifest=[],
            memories=[],
            active_skills="",
            prior_turns=[],
            enable_spawn_agent=True,
        ).with_inputs(
            "task",
            "files_manifest",
            "memories",
            "active_skills",
            "prior_turns",
            "case_id",
        )
    return result


def schedule(examples):
    pairs = []
    for index, case_id in enumerate((*LONG, *WORKSPACE)):
        for repeat in range(1, 4 if case_id in LONG else 3):
            order = (0, 1) if (index + repeat) % 2 else (1, 0)
            pairs.append(
                [
                    examples[case_id]
                    .copy(arm=arm, eval_repeat=repeat)
                    .with_inputs(*examples[case_id].inputs().keys(), "arm")
                    for arm in order
                ]
            )
    Random(7).shuffle(pairs)
    return [member for pair in pairs for member in pair]


def gate(rows):
    expected = {(ex.case_id, ex.eval_repeat, ex.arm) for ex in schedule(cases())}
    actual = {(row["case_id"], row["repeat"], row["arm"]) for row in rows}
    complete = (
        actual == expected
        and len(rows) == 48
        and all(isinstance(row["passed"], bool) for row in rows)
    )

    def passes(ids, arm):
        return sum(
            row["passed"] is True
            for row in rows
            if row["case_id"] in ids and row["arm"] == arm
        )

    counts = {
        group: [passes(ids, arm) for arm in (0, 1)]
        for group, ids in (
            ("long_context", LONG),
            ("fresh", LONG[3:]),
            ("workspace", WORKSPACE),
        )
    }
    base, revised = counts["long_context"]
    fresh_base, fresh_revised = counts["fresh"]
    ws_base, ws_revised = counts["workspace"]
    return {
        "complete": complete,
        "passes": counts,
        "passed": complete
        and revised >= base + 4
        and fresh_revised > fresh_base
        and ws_revised >= ws_base,
    }


def fields(example, prediction):
    try:
        submitted = load_strict_json(prediction.answer)
    except (AttributeError, ValueError, TypeError, RecursionError):
        return {"json_valid": False, "counts_match": None, "last_id_match": None}
    expected = example.verifier.get("expected", {})
    return {
        "json_valid": True,
        "counts_match": (
            isinstance(submitted, dict)
            and isinstance(submitted.get("counts"), dict)
            and all(type(value) is int for value in submitted["counts"].values())
            and submitted["counts"] == expected["counts"]
        )
        if "counts" in expected
        else None,
        "last_id_match": (
            isinstance(submitted, dict)
            and submitted.get("last_id") == expected["last_id"]
        )
        if "last_id" in expected
        else None,
    }


def feedback_metric(
    gold, pred, trace=None, pred_name=None, pred_trace=None, program_trace=None
):
    result = rlm_metric(gold, pred, trace, pred_name, pred_trace, program_trace)
    if pred_name == ACTION:
        checks = fields(gold, pred)
        reason = (
            " The answer failed strict JSON parsing."
            if not checks["json_valid"]
            else ""
        )
        if checks["counts_match"] is False:
            reason += " The counts disagree with the source. Check coverage and clause authority."
        if checks["last_id_match"] is False:
            reason += " The last identifier disagrees with the source. Check chronological order."
        result.feedback += reason
    return result


def action_only(state, trajectories, subsample_scores, candidate_idx, candidate):
    if ACTION not in candidate:
        raise ValueError(f"{ACTION} is absent from the GEPA candidate")
    return [ACTION]


def reservation_amount(amount):
    if type(amount) not in (int, float) or not math.isfinite(amount) or amount < 0:
        raise ValueError("Reservation must be a finite, nonnegative amount")
    return amount


class Meter:
    """Reserve before sending model requests or provisioning a sandbox."""

    def __init__(self, path, *, ceiling=CAP):
        self.ceiling = ceiling
        self.path = path
        reservations = path / "reservations.jsonl"
        usage = path / "provider-usage.jsonl"
        self.reserved = (
            sum(
                reservation_amount(json.loads(line)["usd"])
                for line in reservations.read_text().splitlines()
            )
            if reservations.exists()
            else 0.0
        )
        self.usage = (
            [json.loads(line) for line in usage.read_text().splitlines()]
            if usage.exists()
            else []
        )
        self.stage = "preflight"
        self.lock = threading.Lock()
        self.routes = {
            LUNA: (
                "openai",
                "https://api.openai.com/v1",
                os.environ["OPENAI_API_KEY"],
                (0.10, 0.50),
                (0.125, 0.50),
            )
        }

    def reserve(self, amount, purpose):
        amount = reservation_amount(amount)
        with self.lock:
            if self.ceiling is not None and self.reserved + amount > self.ceiling:
                raise RuntimeError(f"Budget ceiling reached before {purpose}")
            self.reserved += amount
            with (self.path / "reservations.jsonl").open("a") as out:
                out.write(
                    json.dumps({"stage": self.stage, "purpose": purpose, "usd": amount})
                    + "\n"
                )

    def record(self, record):
        with self.lock:
            self.usage.append(record)
            with (self.path / "provider-usage.jsonl").open("a") as out:
                out.write(json.dumps(record) + "\n")

    @contextmanager
    def serve(self):
        meter = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, status, result):
                body = json.dumps(result).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                with suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                if self.path != "/v1/chat/completions" or not 1 <= length <= 250_000:
                    self.reply(
                        400,
                        {
                            "error": {
                                "message": "Ablation request outside text envelope"
                            }
                        },
                    )
                    return
                payload = json.loads(self.rfile.read(length))
                model = payload.get("model")
                if (
                    model not in meter.routes
                    or payload.get("stream")
                    or payload.get("tools")
                ):
                    self.reply(400, {"error": {"message": "Ablation route rejected"}})
                    return
                provider, url, key, rates, bounds = meter.routes[model]
                requested = payload.pop(
                    "max_completion_tokens", payload.pop("max_tokens", 2048)
                )
                output_limit = max(1, min(int(requested or 2048), 2048))
                payload["n"] = 1
                if model == LUNA:
                    payload.update(
                        max_completion_tokens=output_limit,
                        reasoning_effort="none",
                        service_tier="default",
                    )
                else:
                    payload["max_tokens"] = output_limit
                try:
                    meter.reserve(
                        ((length + 2048) * bounds[0] + output_limit * bounds[1]) / 1e6,
                        provider,
                    )
                except RuntimeError as error:
                    self.reply(400, {"error": {"message": str(error)}})
                    return
                try:
                    response = httpx.post(
                        f"{url}/chat/completions",
                        json=payload,
                        headers={"Authorization": f"Bearer {key}"},
                        timeout=55,
                    )
                    data = response.json()
                except (httpx.HTTPError, ValueError) as error:
                    meter.record(
                        {
                            "stage": meter.stage,
                            "provider": provider,
                            "model": model,
                            "error": type(error).__name__,
                            "input_tokens": 0,
                            "output_tokens": 0,
                            "estimated_usd": 0,
                        }
                    )
                    self.reply(
                        502,
                        {"error": {"message": "Ablation provider transport failed"}},
                    )
                    return
                usage = data.get("usage") or {}
                tokens_in = usage.get("prompt_tokens") or 0
                tokens_out = usage.get("completion_tokens") or 0
                meter.record(
                    {
                        "stage": meter.stage,
                        "provider": provider,
                        "model": model,
                        "returned_model": data.get("model"),
                        "status": response.status_code,
                        "input_tokens": tokens_in,
                        "output_tokens": tokens_out,
                        "estimated_usd": (tokens_in * rates[0] + tokens_out * rates[1])
                        / 1e6,
                    }
                )
                if response.is_error:
                    code = (
                        (data.get("error") or {}).get("code")
                        if isinstance(data, dict)
                        else None
                    )
                    data = {
                        "error": {
                            "message": f"{provider} rejected request ({response.status_code})",
                            "code": code,
                        }
                    }
                self.reply(response.status_code, data)

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield f"http://127.0.0.1:{server.server_port}/v1"
            finally:
                server.shutdown()
                thread.join()

    def totals(self):
        return {
            provider: {
                "requests": len(rows),
                "input_tokens": sum(row["input_tokens"] for row in rows),
                "output_tokens": sum(row["output_tokens"] for row in rows),
                "estimated_usd": round(sum(row["estimated_usd"] for row in rows), 6),
                "returned_models": sorted(
                    {row["returned_model"] for row in rows if row.get("returned_model")}
                ),
                "errors": sum(row.get("status") != 200 for row in rows),
            }
            for provider in {row["provider"] for row in self.usage}
            if (rows := [row for row in self.usage if row["provider"] == provider])
        }


@contextmanager
def sandbox(settings, lune, meter, report):
    meter.reserve(SANDBOX_CEILING, "Daytona sandbox")
    with optimize.offline._rlm_execution_context(
        settings, lune, local_interpreter=False, num_threads=1
    ) as pool:
        vm = pool.slots[0].sandbox
        pool.run_coro(vm.refresh_data())
        report["sandboxes"].append(
            {"id": vm.id, "cpu_max": vm.cpu_max, "memory_max": vm.memory_max}
        )
        if (
            vm.cpu_max is None
            or vm.memory_max is None
            or vm.cpu_max > 16
            or vm.memory_max > 32
        ):
            raise RuntimeError("Daytona image resources exceed the reserved bounds")
        yield pool


class PairedPrograms(dspy.Module):
    def __init__(self, programs):
        super().__init__()
        self.control, self.candidate = programs

    def forward(self, arm, **inputs):
        program = self.control if arm == 0 else self.candidate
        return program(**inputs)


def program(settings, lune, pool, examples, incumbent, instruction=None):
    specs, _ = optimize.rlm_cases._build_case_specs(list(examples.values()))
    student = optimize.offline._OfflineWorkspaceProgram(
        settings,
        sub_lm=lune,
        pool=pool,
        optimized_state=incumbent.state,
        case_specs=specs,
    )
    if instruction is not None:
        signature = student.generate_action.signature
        student.generate_action.signature = signature.with_instructions(instruction)
    return student


def native_rows(result):
    for example, prediction, score in result.results:
        outcome = score.get("outcome") if hasattr(score, "get") else None
        measured = isinstance(outcome, RlmCaseOutcome)
        yield dict(
            case_id=example.case_id,
            arm=example.arm,
            repeat=example.eval_repeat,
            passed=outcome.passed if measured else None,
            score=outcome.score if measured else None,
            feedback=outcome.feedback if measured else None,
            telemetry=outcome.telemetry if measured else {},
            **(fields(example, prediction) if measured else {}),
        )


def compare(
    settings, lune, meter, examples, incumbent, report, stage, instructions, save
):
    data = schedule(examples)
    rows = {
        (row["case_id"], row["repeat"], row["arm"]): row
        for row in report.get(stage, [])
    }
    block_scores = report.setdefault("native_evaluation_scores", {}).setdefault(
        stage, []
    )
    for start in range(0, len(data), 12):
        for attempt in range(1, 3):
            pending = [
                ex.without("input_files")
                for ex in data[start : start + 12]
                if rows.get((ex.case_id, ex.eval_repeat, ex.arm), {}).get("passed")
                is None
            ]
            if not pending:
                break
            meter.stage = f"{stage}-{start // 12 + 1}-attempt-{attempt}"
            with sandbox(settings, lune, meter, report) as pool:
                programs = tuple(
                    program(settings, lune, pool, examples, incumbent, text)
                    for text in instructions
                )
                result = dspy.Evaluate(
                    devset=pending,
                    metric=rlm_metric,
                    num_threads=1,
                    max_errors=13,
                )(PairedPrograms(programs))
                for row in native_rows(result):
                    rows[row["case_id"], row["repeat"], row["arm"]] = row
                block_scores.append(result.score)
                report[stage] = list(rows.values())
                save()
            measured = sum(row["passed"] is not None for row in rows.values())
            print(f"{meter.stage}: {measured}/48 outcomes measured", flush=True)
    return gate(list(rows.values()))


def instruction_set(student):
    return {
        name: predictor.signature.instructions
        for name, predictor in student.named_predictors()
    }


def search(
    settings, lune, reflection, meter, examples, incumbent, report, manual, save, output
):
    eligible = []
    records = report["search"] = {}
    for name, metric in (
        ("diagnostic", rlm_metric),
        ("failure_feedback", feedback_metric),
    ):
        meter.stage = name
        log_dir = output / name
        log_dir.mkdir()
        with sandbox(settings, lune, meter, report) as pool:
            seed = program(settings, lune, pool, examples, incumbent, manual)
            progress = optimize.rlm_gepa._GepaProgress(None, None, 24)
            gepa = dspy.GEPA(
                metric=metric,
                reflection_lm=reflection,
                component_selector=action_only,
                instruction_proposer=InstructionProposer(
                    additional_instructions=optimize.rlm_gepa._REFLECTION_GUIDANCE,
                    truncate_history_outputs=True,
                ),
                seed=7,
                num_threads=1,
                max_metric_calls=24,
                reflection_minibatch_size=3,
                track_stats=True,
                log_dir=str(log_dir),
                gepa_kwargs={
                    "callbacks": [progress],
                    "stop_callbacks": MaxMetricCallsStopper(13),
                },
            )
            compiled = gepa.compile(
                seed.deepcopy(),
                trainset=[examples[key] for key in TRAIN],
                valset=[examples[key] for key in LONG],
            )
        detail = compiled.detailed_results
        before, after = instruction_set(seed), instruction_set(compiled)
        action = after[ACTION]
        other_changed = any(
            before[key] != after[key] for key in before if key != ACTION
        )
        training_ids = {
            line.split(" | ")[1]
            for key in TRAIN
            for line in examples[key].input_files["appeals.txt"].decode().splitlines()
        }
        leaks = any(value in action for value in training_ids | set(TRAIN)) or any(
            f'"{key}": {value}' in action
            for case in TRAIN
            for key, value in examples[case].verifier["expected"]["counts"].items()
        )
        gain = (
            detail.val_aggregate_scores[detail.best_idx]
            - detail.val_aggregate_scores[0]
        )
        if action != before[ACTION] and gain > 0 and not other_changed and not leaks:
            eligible.append((gain, name, action))
        records[name] = {
            "gain": gain,
            "search_calls": detail.total_metric_calls,
            "reflection": progress.reflection,
            "candidate_history": optimize.rlm_gepa._extract_gepa_candidate_history(
                detail
            ),
            "instruction_diffs": optimize.rlm_gepa._build_instruction_diffs(
                before, after
            ),
            "embedded_training_values": leaks,
            "other_predictors_changed": other_changed,
        }
        save()
    return max(eligible, key=lambda row: row[0], default=None)


def provision_reflection(meter, base):
    key = os.environ.get("COMMAND_CODE_API_KEY")
    url = "https://api.commandcode.ai/provider/v1"
    if not key:
        raise RuntimeError("Command Code credentials unavailable")
    response = httpx.get(
        f"{url}/models", headers={"Authorization": f"Bearer {key}"}, timeout=15
    )
    if response.is_error or REFLECTION not in {
        row["id"] for row in response.json()["data"]
    }:
        raise RuntimeError(
            "Command Code did not confirm the requested reflection model"
        )
    meter.routes[REFLECTION] = ("command-code", url, key, (0.30, 1.20), (0.30, 1.20))
    return dspy.LM(
        f"openai-chat:{REFLECTION}",
        api_base=base,
        api_key="local-meter",
        cache=False,
        num_retries=0,
        timeout=60,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--incumbent", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--previous-preflight", type=Path)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(mode=0o700, parents=True, exist_ok=args.resume)
    incumbent = RlmIncumbent.model_validate_json(args.incumbent.read_bytes())
    if incumbent.identity.state_sha256 != INCUMBENT:
        raise ValueError("Incumbent digest differs from the original pilot")
    examples = cases()
    settings = Settings().model_copy(
        update={
            "mlflow_tracking_uri": f"sqlite:///{output / 'mlflow.db'}",
            "mlflow_experiment": "fleet-challenge-v1-luna-development",
            "daytona_image": IMAGE,
            "daytona_max_lifetime_minutes": 15,
            "daytona_exec_timeout_seconds": 50,
            "daytona_idle_timeout_minutes": 8,
            "daytona_network_allow_domains": [],
            "daytona_optimize_spot": False,
            "rlm_max_iters": 10,
            "rlm_max_llm_calls": 5,
            "rlm_max_depth": 2,
            "rlm_max_output_chars": 10_000,
        }
    )
    report = {
        "incumbent_sha256": INCUMBENT,
        "image": IMAGE,
        "scoring_model": LUNA,
        "sandboxes": [],
        "recipe_sha256": canonical_json_sha256(
            {
                "runner": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "settings": settings.model_dump(
                    mode="json",
                    include={
                        "rlm_max_iters",
                        "rlm_max_llm_calls",
                        "rlm_max_depth",
                        "rlm_max_output_chars",
                        "daytona_exec_timeout_seconds",
                    },
                ),
                "cases": {
                    key: {
                        "task": example.task,
                        "verifier": example.verifier,
                        "files": {
                            name: hashlib.sha256(data).hexdigest()
                            for name, data in example.input_files.items()
                        },
                    }
                    for key, example in examples.items()
                },
            }
        ),
    }
    meter = Meter(output)
    if args.resume:
        recorded = json.loads((output / "report.json").read_text())
        if any(
            recorded.get(key) != report[key]
            for key in ("incumbent_sha256", "image", "scoring_model", "recipe_sha256")
        ):
            raise ValueError("Resume configuration differs from the original run")
        if (
            args.previous_preflight
            or recorded.get("search")
            or recorded.get("ablation_gate", {}).get("complete")
        ):
            raise ValueError("Resume is only for interrupted ablations")
        recorded.setdefault("prior_mlflow_run_ids", []).append(
            recorded["mlflow_run_id"]
        )
        report = recorded
    if args.previous_preflight:
        previous = json.loads(args.previous_preflight.resolve().read_text())
        if previous.get("ablation"):
            raise ValueError("A previous preflight must contain zero scored rollouts")
        meter.reserve(previous["reserved_usd"], "Previous preflight")
        report["previous_preflight"] = previous
    os.chdir(output)

    def save():
        report.update(
            provider_usage=meter.totals(), reserved_usd=round(meter.reserved, 6)
        )
        path = output / "report.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(report, indent=2, default=str) + "\n")
        temporary.replace(path)

    with meter.serve() as base, optimize.common._mlflow_tracking(settings, "rlm"):
        report["mlflow_run_id"] = optimize.common._active_mlflow_run_id()
        lune = dspy.LM(
            f"openai-chat:{LUNA}",
            api_base=base,
            api_key="local-meter",
            cache=False,
            num_retries=0,
            timeout=60,
            reasoning_effort="none",
        )
        try:
            lune("Reply OK.", max_tokens=16)
            resolved = meter.usage[-1].get("returned_model") or ""
            if resolved != LUNA and not resolved.startswith(f"{LUNA}-"):
                raise RuntimeError("OpenAI response did not confirm GPT-6 Luna")
            with dspy.context(interpreter_factory=interpreter.DaytonaCodeInterpreter):
                parent = program(settings, lune, None, examples, incumbent)
            original = instruction_set(parent)[ACTION]
            manual = original + "\n\n" + GUIDANCE
            report["manual_instruction_diff"] = (
                optimize.rlm_gepa._build_instruction_diffs(
                    {ACTION: original}, {ACTION: manual}
                )
            )
            report["ablation_gate"] = compare(
                settings,
                lune,
                meter,
                examples,
                incumbent,
                report,
                "ablation",
                (None, manual),
                save,
            )
            save()
            if report["ablation_gate"]["passed"]:
                print(
                    "Ablation gate passed. Checking the Command Code proposer.",
                    flush=True,
                )
                try:
                    reflection = provision_reflection(meter, base)
                    candidate = search(
                        settings,
                        lune,
                        reflection,
                        meter,
                        examples,
                        incumbent,
                        report,
                        manual,
                        save,
                        output,
                    )
                    if candidate is not None:
                        report["selected_search_arm"] = candidate[1]
                        report["recheck_gate"] = compare(
                            settings,
                            lune,
                            meter,
                            examples,
                            incumbent,
                            report,
                            "recheck",
                            (manual, candidate[2]),
                            save,
                        )
                except (RuntimeError, ValueError, httpx.HTTPError, KeyError) as error:
                    report["search_error"] = f"{type(error).__name__}: {error}"
                    print(report["search_error"], flush=True)
        finally:
            save()
            try:
                mlflow.log_artifact(str(output / "report.json"))
                for stage in ("ablation", "recheck"):
                    for arm in (0, 1):
                        rows = [r for r in report.get(stage, []) if r["arm"] == arm]
                        if rows:
                            latency = [
                                r["telemetry"]["elapsed_ms"]
                                for r in rows
                                if r["telemetry"].get("elapsed_ms") is not None
                            ]
                            mlflow.log_metrics(
                                {
                                    f"{stage}.{arm}.exact_passes": sum(
                                        r["passed"] is True for r in rows
                                    ),
                                    f"{stage}.{arm}.measured": sum(
                                        r["passed"] is not None for r in rows
                                    ),
                                    f"{stage}.{arm}.median_ms": median(latency)
                                    if latency
                                    else 0,
                                }
                            )
            except Exception as error:
                print(f"MLflow export failed: {type(error).__name__}", flush=True)
            mlflow.flush_trace_async_logging()
    print(
        json.dumps(
            {
                key: report[key]
                for key in ("ablation_gate", "mlflow_run_id")
                if key in report
            }
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
