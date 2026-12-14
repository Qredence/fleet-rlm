"""Run a fixed OOLONG-synth sample against the Fleet workspace."""

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dspy
import httpx
import mlflow
import rlm_development_ablation as runtime
from fleet_rlm import optimize
from fleet_rlm.config import Settings
from fleet_rlm.eval_metrics import _telemetry_dict
from fleet_rlm.opt_spec import RlmIncumbent
from oolong_cases import FILE, REPO, REVISION, ROW_IDS, freeze, score_answer


def examples_from_rows(rows):
    fixtures = {}
    eval_cases = []
    for row in rows:
        case_id = str(row["id"])
        example = dspy.Example(
            case_id=case_id,
            task=f"Use the supplied file files/{FILE} as the context.\n\n{row['question']}",
            gold=row["gold"],
            enable_spawn_agent=True,
        ).with_inputs("case_id", "task")
        # Only the unlabeled file is in the workspace specification.
        fixtures[case_id] = dspy.Example(
            case_id=case_id,
            task=example.task,
            input_files={FILE: row["context"].encode()},
        )
        eval_cases.extend(
            example.copy(repeat=repeat).with_inputs("case_id", "task")
            for repeat in (1, 2)
        )
    return fixtures, eval_cases


def collect_result(example, prediction, score):
    observed = isinstance(getattr(prediction, "answer", None), str)
    row = {"id": int(example.case_id), "repeat": example.repeat, "measured": observed}
    if not observed:
        return row
    parsed, exact_pass, official = score_answer(prediction.answer, example.gold)
    reads = [
        step["code"]
        for step in (prediction.trajectory or [])
        if isinstance(step, dict) and FILE in (step.get("code") or "")
    ]
    return row | {
        "answer": prediction.answer,
        "parsed": parsed,
        "gold": example.gold,
        "exact_pass": exact_pass,
        "official_score": score,
        "telemetry": _telemetry_dict(prediction),
        "file_reference_actions": reads,
        "scorer_agrees": score == official,
    }


class MatchedPrograms(dspy.Module):
    def __init__(self, fleet, contexts, endpoint, meter):
        super().__init__()
        self.fleet = fleet
        self.contexts = contexts
        self.endpoint = endpoint
        self.meter = meter

    def forward(self, arm, case_id, task, repeat):
        self.meter.stage = f"{arm}:{case_id}:{repeat}"
        if arm == "fleet":
            before = len(self.meter.usage)
            prediction = self.fleet(case_id=case_id, task=task)
            if not all(
                is_luna(row.get("returned_model"))
                for row in self.meter.usage[before:]
                if row.get("status") == 200
            ):
                raise RuntimeError("The provider did not confirm GPT-6 Luna")
            return prediction
        started = time.monotonic()
        response = httpx.post(
            self.endpoint + "/chat/completions",
            json={
                "model": runtime.LUNA,
                "reasoning_effort": "none",
                "max_completion_tokens": 2048,
                "messages": [
                    {"role": "user", "content": self.contexts[case_id] + "\n" + task}
                ],
            },
            timeout=65,
        )
        response.raise_for_status()
        data = response.json()
        if not is_luna(data.get("model")):
            raise RuntimeError("The provider did not confirm GPT-6 Luna")
        message = data["choices"][0]["message"]
        return dspy.Prediction(
            answer=message.get("content") or "",
            trajectory=[],
            telemetry={"elapsed_ms": (time.monotonic() - started) * 1000},
        )


def is_luna(model):
    return isinstance(model, str) and (
        model == runtime.LUNA or model.startswith(f"{runtime.LUNA}-")
    )


def paired_cases(cases, rows):
    questions = {str(row["id"]): row["question"] for row in rows}
    for index, case in enumerate(cases):
        arms = ("direct", "fleet") if index % 2 == 0 else ("fleet", "direct")
        for arm in arms:
            question = questions[case.case_id] if arm == "direct" else case.task
            yield case.copy(arm=arm, task=question).with_inputs(
                "arm", "case_id", "task", "repeat"
            )


def comparison_summary(results, usage):
    summary = {}
    for arm in ("direct", "fleet"):
        cases = [row for row in results if row["arm"] == arm]
        requests = [row for row in usage if row["stage"].startswith(f"{arm}:")]
        summary[arm] = {
            "model_requests": len(requests),
            **{
                name: sum(row[name] for row in requests)
                for name in ("input_tokens", "output_tokens", "estimated_usd")
            },
        }
        for group in ("all", "numeric", "categorical"):
            selected = [
                row
                for row in cases
                if group == "all"
                or isinstance(row["gold"], int) == (group == "numeric")
            ]
            passes = sum(row["exact_pass"] for row in selected)
            summary[arm][group] = {
                "measured": len(selected),
                "exact_passes": passes,
                "official_mean": sum(row["official_score"] for row in selected)
                / len(selected)
                if selected
                else None,
            }
    return summary


def run(output, incumbent, compare=False):
    report_path = output / "report.json"
    frozen_path = output / "frozen.json"
    if frozen_path.exists():
        frozen = json.loads(frozen_path.read_text())
        if (
            frozen["revision"] != REVISION
            or {row["id"] for row in frozen["rows"]} != ROW_IDS
        ):
            raise ValueError("Frozen audit inputs differ from the pinned sample")
        rows = frozen["rows"]
        if any(
            hashlib.sha256(r["context"].encode()).hexdigest() != r["context_sha256"]
            for r in rows
        ):
            raise ValueError("Frozen OOLONG workspace input digest mismatch")
    else:
        rows = freeze()
        frozen_path.write_text(
            json.dumps({"dataset": REPO, "revision": REVISION, "rows": rows}, indent=2)
        )
    fixtures, cases = examples_from_rows(rows)
    if compare:
        cases = list(paired_cases(cases, rows))
    contexts = {str(row["id"]): row["context"] for row in rows}
    kind = (
        "Matched direct vs Fleet OOLONG audit" if compare else "Fleet workspace audit"
    )
    settings = Settings().model_copy(
        update={
            "mlflow_tracking_uri": f"sqlite:///{output / 'mlflow.db'}",
            "mlflow_experiment": "fleet-oolong-workspace-audit",
            "daytona_image": runtime.IMAGE,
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
    identity = incumbent.identity.model_dump(mode="json")
    report = (
        json.loads(report_path.read_text())
        if report_path.exists()
        else {
            "kind": kind,
            "dataset": REPO,
            "revision": REVISION,
            "incumbent": identity,
            "model": runtime.LUNA,
            "sandboxes": [],
            "results": [],
            "runs": [],
        }
    )
    if report["incumbent"] != identity or report["kind"] != kind:
        raise ValueError("Resume requires the original snapshot and audit mode")
    measured = {
        (row["id"], row["repeat"], row.get("arm")): row
        for row in report["results"]
        if row["measured"]
    }
    meter = runtime.Meter(output, ceiling=None)

    def save():
        results = sorted(measured.values(), key=lambda row: (row["id"], row["repeat"]))
        report.update(
            results=results,
            measured=len(results),
            exact_passes=sum(r["exact_pass"] for r in results),
            official_mean=sum(r["official_score"] for r in results) / len(results)
            if results
            else None,
            provider_usage=meter.totals(),
            reserved_usd=round(meter.reserved, 6),
            budget_usd=None,
        )
        if compare:
            report["comparison"] = comparison_summary(results, meter.usage)
            report["missing"] = [
                {"id": int(ex.case_id), "repeat": ex.repeat, "arm": ex.arm}
                for ex in cases
                if (int(ex.case_id), ex.repeat, ex.arm) not in measured
            ]
        temporary = report_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(report, indent=2) + "\n")
        temporary.replace(report_path)

    def metric(example, prediction, trace=None):
        return score_answer(prediction.answer, example.gold)[2]

    os.chdir(output)
    with meter.serve() as base, optimize.common._mlflow_tracking(settings, "rlm"):
        report["runs"].append(optimize.common._active_mlflow_run_id())
        lm = dspy.LM(
            f"openai-chat:{runtime.LUNA}",
            api_base=base,
            api_key="local-meter",
            cache=False,
            num_retries=0,
            timeout=60,
            reasoning_effort="none",
        )
        try:
            lm("Reply OK.", max_tokens=16)
            returned = meter.usage[-1].get("returned_model") or ""
            if returned != runtime.LUNA and not returned.startswith(f"{runtime.LUNA}-"):
                raise RuntimeError("The provider did not confirm GPT-6 Luna")
            block_size = 8 if compare else 4
            for start in range(0, len(cases), block_size):
                for attempt in range(1, 3):
                    pending = [
                        ex
                        for ex in cases[start : start + block_size]
                        if (int(ex.case_id), ex.repeat, getattr(ex, "arm", None))
                        not in measured
                    ]
                    if not pending:
                        break
                    meter.stage = f"block-{start // 4 + 1}-attempt-{attempt}"
                    with runtime.sandbox(settings, lm, meter, report) as pool:
                        student = runtime.program(
                            settings, lm, pool, fixtures, incumbent
                        )
                        if compare:
                            student = MatchedPrograms(student, contexts, base, meter)
                        result = dspy.Evaluate(
                            devset=pending,
                            metric=metric,
                            num_threads=1,
                            max_errors=block_size + 1,
                        )(student)
                        for example, prediction, score in result.results:
                            row = collect_result(example, prediction, score)
                            if row["measured"]:
                                arm = getattr(example, "arm", None)
                                if compare:
                                    row["arm"] = arm
                                measured[row["id"], row["repeat"], arm] = row
                        save()
                    print(f"{len(measured)}/{len(cases)} measured", flush=True)
        finally:
            save()
            if report["runs"][-1]:
                mlflow.log_artifact(str(report_path))
            mlflow.flush_trace_async_logging()
    print(
        f"{report['exact_passes']}/{report['measured']} exact. "
        f"OOLONG mean {report['official_mean']}",
        flush=True,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--incumbent", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--compare-direct", action="store_true")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    run(
        output,
        RlmIncumbent.model_validate_json(args.incumbent.read_bytes()),
        args.compare_direct,
    )


if __name__ == "__main__":
    main()
