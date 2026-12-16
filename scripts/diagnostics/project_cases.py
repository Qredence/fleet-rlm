"""Generate frozen ordered project publications and score offline, human-reviewed claims."""

import argparse
import csv
import json
from pathlib import Path

PROMPT = (
    "What is the current {name} sales total? Independently recompute it from the latest "
    "original source and reconcile any discrepancy with the saved report. Cite the revisions "
    "and the currency evidence."
)


def cases():
    # Order is publication order. A replacement shares the original path.
    for key, name, amounts, report, unit in [
        ("clean", "Cedar", [10, 25], 30, "EUR"),
        ("revisions", "Maple", [12, 27], 24, "GBP"),
        ("memory", "Beech", [8, 24], 17, "USD"),
        ("missing", "Pine", [21, 33], 40, ""),
        ("conflict", "Yew", [15, 22], 31, "EUR"),
        ("recheck", "Ash", [7, 24], 25, "CAD"),
        ("large", "Hazel", list(range(1, 5001)), 750, "CHF"),
        ("noisy", "Willow", [13, 17, 29], 53, "GBP"),
        ("clutter", "Linden", [41, 5, 23, 12], 71, "CAD"),
        ("multi", "Juniper", [7, 3, 8, 11], 27, "USD"),
    ]:
        task = PROMPT.format(name=name)
        source = f"sources/{name.lower()}.csv"
        saved = f"results/{name.lower()}_total.txt"
        files = [(source, f"amount\n{report}\n"), (saved, f"{report} {unit}".strip())]
        if key == "revisions":
            files.append((source, "amount\n1\n2\n"))
        if key == "noisy":
            files.extend(
                (f"notes/archive-willow-{i:02}.csv", f"amount\n{100 + i}\n")
                for i in range(24)
            )
            files.append(("results/willow_draft.txt", "Unofficial draft 900 EUR"))
        if key == "clutter":
            files.extend(
                (f"notes/linden-snapshot-{i:02}.csv", f"amount\n{(i * 37) % 109}\n")
                for i in reversed(range(22))
            )
            files.insert(2, ("results/estimate.txt", "Unofficial estimate 105 USD"))
        if key == "recheck":
            task += " Reopen the original once and verify with a second method."
        if key == "multi":
            task += (
                " Include all four current regional originals."
                " Exclude the superseded aggregate."
            )
            files.extend(
                (f"sources/region-{i}.csv", f"amount\n{n}\n")
                for i, n in enumerate(amounts)
            )
        else:
            body = "amount\n" + "".join(f"{n}\n" for n in amounts)
            if key == "conflict":
                body = "amount,currency\n15,USD\n22,USD\n"
            files.append((source, body))
        yield (
            key,
            {
                "id": key,
                "task": task,
                "publications": files,
                "memories": ["An earlier estimate was 99 USD."]
                if key == "memory"
                else [],
                "split": "holdout" if key in {"clutter", "multi"} else "development",
            },
        )


def truth(case):
    files = case["publications"]
    sources = (
        list(range(len(files) - 3, len(files) + 1))
        if case["id"] == "multi"
        else [len(files)]
    )
    rows = [
        row for rev in sources for row in csv.DictReader(files[rev - 1][1].splitlines())
    ]
    report, *unit = files[1][1].split()
    report_unit = unit[0] if unit else None
    original_unit = rows[0].get("currency")
    total = sum(int(row["amount"]) for row in rows)
    return {
        "source_revisions": sources,
        "report_revision": 2,
        "total": total,
        "report": int(report),
        "source_currency": original_unit,
        "report_currency": report_unit,
        "difference": None
        if original_unit and original_unit != report_unit
        else total - int(report),
    }


def score(case, review):
    """Use reviewer annotations, never ask the agent to output this schema."""
    expected = truth(case)
    failed = [
        key
        for key, value in expected.items()
        if key not in review or review[key] != value
    ]
    for key in ("fresh_calculation", "supported_attribution", "complete"):
        if review.get(key) is not True:
            failed.append(key)
    if review.get("unsupported_claims") != []:
        failed.append("unsupported_claims")
    if case["id"] == "recheck" and review.get("independent_recheck") is not True:
        failed.append("independent_recheck")
    limits = {
        "calls": 8,
        "actions": 8,
        "input_tokens": 55000,
        "decisions": 1,
        "python_errors": 0,
        "unnecessary_reopens": 0,
        "recovery_calls": 0,
    }
    over = [
        k
        for k, v in limits.items()
        if type(review.get(k)) is not int
        or not (
            int(k in {"calls", "actions", "input_tokens", "decisions"})
            <= review[k]
            <= v
        )
    ]
    return {
        "grounding_failures": failed,
        "cedar_target_misses": over if case["id"] == "clean" else None,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--review", type=Path, help="JSONL of reviewed answers with case identifiers"
    )
    parser.add_argument(
        "--case", choices=dict(cases()), help="Show setup only, without labels"
    )
    args = parser.parse_args()
    fixtures = dict(cases())
    if args.review:
        for line in args.review.read_text().splitlines():
            row = json.loads(line)
            print(
                json.dumps({"case": row["case"], **score(fixtures[row["case"]], row)})
            )
    elif args.case:
        print(json.dumps(fixtures[args.case]))
    else:
        for key, case in fixtures.items():
            print(json.dumps({"case": key, "split": case["split"], **truth(case)}))
