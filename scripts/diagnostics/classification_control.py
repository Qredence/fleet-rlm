"""Measure classification coverage and counting on paired development fixtures."""

import argparse
import csv
import io
import json
import os
import re
from pathlib import Path
from random import Random

import dspy
import mlflow
import rlm_development_ablation as runtime
from dspy.teleprompt.gepa.gepa_utils import ScoreWithFeedback
from fleet_rlm import optimize
from fleet_rlm.config import Settings
from fleet_rlm.eval_metrics import _telemetry_dict, label_count_evidence
from fleet_rlm.opt_spec import RlmIncumbent

ARTIFACT = "artifacts/labels.json"
PHRASES = {
    "open": (
        "The issue remains unresolved",
        "The request is still under review",
        "No decision has been recorded",
    ),
    "closed": (
        "The issue has been resolved",
        "Review is complete and the case was closed",
        "A decision was recorded and no further action is due",
    ),
}


REVIEWED = (
    (
        (
            "The vendor marked its own ticket complete. Our acceptance check is scheduled Friday.",
            "open",
        ),
        (
            "The queue still shows a red badge. It is stale; the owner accepted the repair and "
            "closed the case.",
            "closed",
        ),
        (
            "The replacement works. The owner has kept the case active until the old unit is "
            "collected.",
            "open",
        ),
        (
            "No reply came from the reporter. Under the agreed policy the owner formally "
            "retired the case.",
            "closed",
        ),
        (
            "A closure email was queued but withdrawn after the error returned. Investigation "
            "resumed.",
            "open",
        ),
        (
            "The fix requires a separate maintenance job. The original report was disposed of "
            "as a duplicate.",
            "closed",
        ),
        (
            "The suggested workaround was accepted for tonight. Permanent remediation is still "
            "tracked here.",
            "open",
        ),
        (
            "The customer may come back with new evidence. Today the reviewer issued final "
            "disposition.",
            "closed",
        ),
        (
            "The report was called resolved yesterday. A supervisor reopened it on this "
            "morning's evidence.",
            "open",
        ),
        (
            "The dashboard says pending because export failed. The authoritative register "
            "records closure.",
            "closed",
        ),
        (
            "The work is finished on paper, but sign-off was rejected and assigned back to the "
            "team.",
            "open",
        ),
        (
            "The reviewer rejected reimbursement and issued a final decision. The appeal was "
            "closed.",
            "closed",
        ),
    ),
    (
        (
            "The return label expired. The warehouse still owes a decision about the missing "
            "parcel.",
            "open",
        ),
        (
            "A refund was declined. The dispute ended when the final appeal period expired and "
            "the case was archived.",
            "closed",
        ),
        (
            "The seller has paid. Finance is keeping the record active while it verifies the "
            "transfer.",
            "open",
        ),
        (
            "The claimant is unhappy with the amount. The settlement was accepted and the "
            "dispute closed.",
            "closed",
        ),
        (
            "The note says to archive on receipt. Receipt has not occurred and the case is "
            "still assigned.",
            "open",
        ),
        (
            "A new claim might be allowed later. This claim was conclusively withdrawn.",
            "closed",
        ),
        (
            "The reviewer thought no follow-up was needed. A reopened appeal is awaiting a "
            "hearing date.",
            "open",
        ),
        (
            "The returned goods were destroyed. The investigator signed off and marked the "
            "claim resolved.",
            "closed",
        ),
        (
            "The appeal deadline passed, but the chair granted an extension and is still "
            "accepting submissions.",
            "open",
        ),
        (
            "The review had been delayed. The final determination was recorded today and the "
            "file closed.",
            "closed",
        ),
        (
            "The request is no longer with intake. It moved to a reviewer who has yet to rule.",
            "open",
        ),
        (
            "A payment remains listed in a separate ledger. The adjudicator closed this case "
            "after settlement.",
            "closed",
        ),
    ),
    (
        (
            "Workers were told to stand down overnight. The investigation resumes when the lab "
            "results arrive.",
            "open",
        ),
        (
            "Operations still carries an old alert. The incident commander ended the response "
            "and closed the incident.",
            "closed",
        ),
        (
            "The valve now passes its test. The incident remains active until the cause is "
            "confirmed.",
            "open",
        ),
        (
            "A follow-up improvement was filed separately. The incident response was concluded "
            "and signed off.",
            "closed",
        ),
        (
            "The site was cleared to operate temporarily. The incident review is still in "
            "progress.",
            "open",
        ),
        (
            "The review found no fault, and the coordinator removed the case from active tracking.",
            "closed",
        ),
        (
            "The response was closed at noon but reopened after a matching alarm at two.",
            "open",
        ),
        (
            "The inspection team never identified a cause. The authorized final disposition "
            "nevertheless closed the record.",
            "closed",
        ),
        (
            "The checklist was signed provisionally. The incident owner withdrew the sign-off "
            "pending another check.",
            "open",
        ),
        (
            "Several action items migrated to a new project. The original incident was formally "
            "closed.",
            "closed",
        ),
        (
            "No work is planned this week. The owner deferred the decision and kept the record "
            "active.",
            "open",
        ),
        (
            "An analyst proposed reopening it. The owner declined and the closed status stands.",
            "closed",
        ),
    ),
)


def fixtures(reviewed=False, *, extended=False):
    examples, specs = [], {}
    sizes = (188,) if extended else (24, 40, 64)
    for lineage, size in enumerate(sizes, start=3 if extended else 0):
        random = Random(9831 + lineage)
        gold = {}
        records = []
        statuses = ["open"] * 79 + ["closed"] * 109 if extended else []
        random.shuffle(statuses)
        for index in range(size):
            key = f"R{index + 1:03}"
            final = statuses[index] if extended else random.choice(tuple(PHRASES))
            old = random.choice(tuple(PHRASES))
            before, after = random.choice(PHRASES[old]), random.choice(PHRASES[final])
            gold[key] = final
            records.append(
                (key, f"Superseded note: {before}. Current status: {after}.", final)
            )
        if reviewed:
            records = [
                (f"R{n:03}", text, label)
                for n, (text, label) in enumerate(REVIEWED[lineage], 1)
            ]
            random.shuffle(records)
            records = [
                (f"R{n:03}", text, label)
                for n, (_, text, label) in enumerate(records, 1)
            ]
            gold = {key: label for key, _, label in records}
        for labeled in (True, False):
            file = io.StringIO(newline="")
            writer = csv.writer(file)
            writer.writerow(("id", "record", "label") if labeled else ("id", "record"))
            writer.writerows(row if labeled else row[:2] for row in records)
            key = f"{lineage}-{'labeled' if labeled else 'unlabeled'}"
            task = (
                "Read files/records.csv. "
                + (
                    "The label column gives each row's status. "
                    if labeled
                    else "Classify each row as open or closed using its current status only. "
                )
                + "Save artifacts/labels.json as a JSON object mapping every row id to its label. "
                "Check that every input id occurs exactly once and then count open labels from "
                "that mapping. Return only a JSON object with the integer key open_count. "
                "Submit the JSON as a string and attach the labels file."
            )
            specs[key] = dspy.Example(
                case_id=key,
                task=task,
                input_files={"records.csv": file.getvalue().encode()},
            )
            examples.append(
                dspy.Example(
                    case_id=key, task=task, lineage=lineage, labeled=labeled, gold=gold
                ).with_inputs("case_id", "task")
            )
    return examples, specs


_RECHECK = re.compile(r"\b(?:re-?check|revisit|second pass)\b", re.IGNORECASE)


def record_exposure(spans, records: dict[str, str]):
    """Count literal source text in distinct LM prompts, excluding generated answers."""
    if (
        not records
        or not all(records.values())
        or len(set(records.values())) != len(records)
    ):
        raise ValueError("Exposure requires unique nonempty record texts")
    parents = {s.span_id: s.name for s in spans}
    seen = dict.fromkeys(records, 0)
    queries = dict.fromkeys(records, 0)
    rechecks = set()
    for span in spans:
        if span.name != "LM.__call__":
            continue
        prompt = (span.inputs or {}).get("prompt")
        if isinstance(prompt, dict):
            texts = []
            for message in prompt.get("messages", []):
                if message.get("role") == "user":
                    texts.append(message.get("content"))
                    texts.extend(part.get("text") for part in message.get("parts", []))
        else:
            texts = [prompt]
        for key, source in records.items():
            matching = [t for t in texts if isinstance(t, str) and source in t]
            if not matching:
                continue
            seen[key] += 1
            if parents.get(span.parent_id) == "daytona.python.execute":
                if queries[key] and any(_RECHECK.search(t) for t in matching):
                    rechecks.add(key)
                queries[key] += 1
    return {
        "observed": sum(n > 0 for n in seen.values()),
        "unseen_ids": [key for key, n in seen.items() if not n],
        "explicit_recheck_ids": sorted(rechecks),
        "queried": sum(n > 0 for n in queries.values()),
        "repeated_queries": sum(max(0, n - 1) for n in queries.values()),
        "counts": queries,
    }


def verify(gold, pred, trace=None, pred_name=None, pred_trace=None, program_trace=None):
    raw = getattr(pred, "artifacts", {}) or {}
    payload = raw.get(ARTIFACT) or raw.get("labels.json")
    result = label_count_evidence(
        gold.gold,
        payload,
        getattr(pred, "answer", ""),
        label="open",
        count_key="open_count",
    )
    return ScoreWithFeedback(
        score=float(result["passed"]), feedback=json.dumps(result), outcome=result
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--incumbent", type=Path, required=True)
    parser.add_argument("--reviewed", action="store_true")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    incumbent = RlmIncumbent.model_validate_json(args.incumbent.read_bytes())
    cases, specs = fixtures(reviewed=args.reviewed)
    settings = Settings().model_copy(
        update={
            "mlflow_tracking_uri": f"sqlite:///{output / 'mlflow.db'}",
            "mlflow_experiment": "fleet-classification-control",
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
    meter = runtime.Meter(output, ceiling=9.0)
    report = {
        "incumbent": incumbent.identity.model_dump(mode="json"),
        "sandboxes": [],
        "fixture_suite": "reviewed" if args.reviewed else "original",
        "results": [],
    }
    rows = report["results"]

    def save():
        report.update(provider_usage=meter.totals(), reserved_usd=meter.reserved)
        (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")

    os.chdir(output)
    with meter.serve() as base, optimize.common._mlflow_tracking(settings, "rlm"):
        report["mlflow_run_id"] = optimize.common._active_mlflow_run_id()
        luna = dspy.LM(
            f"openai-chat:{runtime.LUNA}",
            api_base=base,
            api_key="local-meter",
            cache=False,
            num_retries=0,
            timeout=60,
            reasoning_effort="none",
        )
        try:
            luna("Reply OK.", max_tokens=16)
            if meter.usage[-1].get("returned_model") != runtime.LUNA:
                raise RuntimeError("The provider did not confirm GPT-6 Luna")
            for lineage in range(3):
                pending = [
                    ex.copy(repeat=repeat).with_inputs("case_id", "task")
                    for repeat in (1, 2)
                    for ex in cases[2 * lineage : 2 * lineage + 2][
                        :: 1 if repeat == 1 else -1
                    ]
                ]
                for attempt in range(1, 3):
                    if not pending:
                        break
                    meter.stage = f"lineage-{lineage}-attempt-{attempt}"
                    with runtime.sandbox(settings, luna, meter, report) as pool:
                        student = runtime.program(
                            settings, luna, pool, specs, incumbent
                        )
                        result = dspy.Evaluate(
                            devset=pending, metric=verify, num_threads=1, max_errors=5
                        )(student)
                        pending = []
                        for ex, pred, score in result.results:
                            if not isinstance(score, ScoreWithFeedback):
                                pending.append(ex)
                                continue
                            rows.append(
                                {
                                    "lineage": ex.lineage,
                                    "labeled": ex.labeled,
                                    "repeat": ex.repeat,
                                    **score.outcome,
                                    "telemetry": _telemetry_dict(pred),
                                }
                            )
                        save()
                print(f"{len(rows)}/12 outcomes measured", flush=True)
            repeatable = [
                lineage
                for lineage in range(3)
                if len(group := [r for r in rows if r["lineage"] == lineage]) == 4
                and all(r["passed"] == r["labeled"] for r in group)
            ]
            report["repeatable_hidden_failure_lineages"] = repeatable
            report["gepa_gate"] = len(rows) == 12 and len(repeatable) >= 2
        finally:
            save()
            mlflow.log_artifact(str(output / "report.json"))
            mlflow.flush_trace_async_logging()


if __name__ == "__main__":
    main()
