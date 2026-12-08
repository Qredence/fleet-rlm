"""Deterministic Fleet challenge v1 fixtures and the reference labels used to author them."""

import csv
import io
import json
from collections import Counter
from random import Random

_SPLITS = ("train", "val", "holdout")
_REGIONS = (("Alder", "Birch", "Cedar"), ("Amber", "Jade", "Onyx"), ("North", "East", "West"))
_OUTCOMES = (
    ("permission takes effect", "the panel cleared the request", "may now proceed"),
    (
        "permission remains withheld",
        "the panel closed the request without consent",
        "cannot proceed",
    ),
    ("a later review must decide", "the panel deferred judgment", "awaits a second decision"),
)
_CONTEXT_TASKS = (
    "Return the counts of final approvals for each office, then the ID of the "
    "last approved appeal.",
    "Return the counts of final denials for each office, then the ID of the last denied appeal.",
    "Return the counts of unresolved final decisions for each office, then the ID of the "
    "last unresolved appeal.",
)


def _csv(rows):
    buffer = io.StringIO(newline="")
    csv.writer(buffer, lineterminator="\n").writerows(rows)
    return buffer.getvalue().encode()


def _context(split, variant, random, *, fresh=False):
    offices = ("Harbor", "Mesa", "Vale") if fresh else _REGIONS[split]
    outcomes = (
        (
            (
                "the request is granted",
                "the authorization is now in force",
                "the filing may advance",
            ),
            ("the filing was refused", "no authorization was issued", "leave to act was denied"),
            ("a decision is still pending", "the matter remains open", "a later panel must decide"),
        )
        if fresh
        else _OUTCOMES
    )
    records = []
    counts = dict.fromkeys(offices, 0)
    witness = None
    for number in range((384, 768, 1536)[variant]):
        office = random.choice(offices)
        old, final = random.randrange(3), random.randrange(3)
        ticket = f"{random.getrandbits(44):011x}"
        old_text = random.choice(outcomes[old])
        final_text = random.choice(outcomes[final])
        alternatives = (
            f"Preliminary notes said {old_text}. On appeal {final_text} for this filing.",
            f"The final docket says {final_text}, superseding an earlier minute ({old_text}).",
            f"The hearing clerk recalled that {old_text}. "
            f"The signed order instead states {final_text}.",
        )
        if fresh:
            alternatives = (
                f"The disposition on the signed register is that {final_text}; "
                f"for the record, the withdrawn recommendation had said {old_text}.",
                f"Staff initially advised that {old_text}, a recommendation the board replaced. "
                f"The controlling decision provides that {final_text}.",
                f"The binding ruling ({final_text}) replaced the draft, "
                f"which had stated {old_text}.",
            )
        record = random.choice(alternatives)
        records.append(f"{number + 1:05d} {office} | {ticket} | {record}")
        if final == variant:
            counts[office] += 1
            witness = ticket
    files = {"appeals.txt": ("\n".join(records) + "\n").encode()}
    task = (
        "Audit the full appeals.txt ledger in chronological file order. "
        "Each line contains an office, "
        "an opaque appeal ID, a superseded preliminary opinion and a final outcome. "
        "Count each appeal "
        "once using only its final outcome, even when the preliminary opinion is "
        "repeated after the "
        "final one. "
        + _CONTEXT_TASKS[variant]
        + " Return only a JSON object with counts (office names as keys) and last_id (string)."
    )
    return (
        files,
        task,
        {"type": "json", "strict_json": True, "expected": {"counts": counts, "last_id": witness}},
    )


def _workspace_tables(split, random):
    regions = _REGIONS[split]
    accounts = [(f"{region[:2]}-{n:03d}", region) for region in regions for n in range(1, 25)]
    ledger = []
    latest = []
    for number, (account, region) in enumerate(accounts):
        symbol = f"REF-{random.getrandbits(40):010x}"
        quantity, rate = random.randrange(3, 39), random.randrange(12, 72)
        status = "approved" if random.randrange(5) else "void"
        ledger.append((symbol, account, 1, "approved", quantity + 7, rate + 5))
        ledger.append((symbol, account, 2, status, quantity, rate))
        if status == "approved":
            adjustment = quantity * rate - (quantity * rate * (3 + split) // 100)
            latest.append((region, symbol, adjustment))
        if number % 5 == 0:
            ledger.append((symbol, account, 0, "approved", quantity + 14, rate + 8))
    random.shuffle(ledger)
    counts = Counter(region for region, _, _ in latest)
    totals = Counter()
    for region, _, amount in latest:
        totals[region] += amount
    witness = max(latest, key=lambda row: (row[2], row[1]))
    source = f"CORRECTION-{split + 41}#p2"
    files = {
        "accounts.csv": _csv([("account", "region"), *accounts]),
        "ledger.csv": _csv(
            [("reference", "account", "revision", "status", "quantity", "unit_cents"), *ledger]
        ),
        "policy.txt": (
            f"Policy excerpt OLD-{split + 9}#p1, 2024-06-08, "
            "retained for audit only: discount 20%.\n"
            f"Policy excerpt {source}, 2024-09-11, signed correction: discount {3 + split}%. "
            "Compute gross integer cents from quantity times unit_cents; "
            "floor the discount in cents "
            "before subtracting it. Only the highest numeric revision counts, and void references "
            "are excluded even when an earlier revision was approved.\n"
        ).encode(),
    }
    return files, dict(counts), dict(totals), witness, source


def _workspace(split, variant, random):
    files, counts, totals, witness, source = _workspace_tables(split, random)
    task = (
        "Reconcile ledger.csv with accounts.csv under the applicable signed policy in policy.txt. "
        "Rows are unordered. Join accounts to regions and use integer cents. "
    )
    if variant == 1:
        positions = dict(zip(_REGIONS[split], (20, 90, 160), strict=True))
        task += (
            "Plot counts of eligible approved references by region to "
            "artifacts/approved.svg and attach it. "
            "Use a simple top-level SVG rect per bar, x positions "
            + ", ".join(f"{k}={v}" for k, v in positions.items())
            + ", baseline y=140 and four SVG units per reference. Put each exact region name in a "
            "top-level SVG text element with its x inside its own bar. "
            "Use no CSS, transforms or clipping. "
            "Return only a JSON object containing counts (region to integer)."
        )
        bars = {region: {"x": x, "value": counts[region]} for region, x in positions.items()}
        return (
            files,
            task,
            {
                "type": "artifact",
                "answer_verifier": {
                    "type": "json",
                    "strict_json": True,
                    "expected": {"counts": counts},
                },
                "artifacts": {
                    "artifacts/approved.svg": {
                        "svg_bars": {"baseline": 140, "units_per_value": 4, "bars": bars}
                    }
                },
            },
        )
    if variant == 2:
        task += (
            "Return JSON only with region, reference, net_cents, and source. Report the single "
            "highest eligible net amount; break ties by lexicographically greatest reference. "
            "The source must be the exact source ID including page for the applicable discount."
        )
        answer = dict(
            zip(("region", "reference", "net_cents", "source"), (*witness, source), strict=True)
        )
    else:
        task += (
            "Return JSON only with totals mapping region to final net cents and approved mapping "
            "region to the number of eligible references."
        )
        answer = {"totals": totals, "approved": counts}
    return files, task, {"type": "json", "strict_json": True, "expected": answer}


def _case(split, family, variant):
    random = Random(90_317 + 73_381 * split + 709 * variant + 4_109 * (family == "workspace"))
    builder = _context if family == "long-context" else _workspace
    return builder(split, variant, random)


def get_case_fixtures(fixture_id):
    split, family, index = fixture_id.split(":")
    files, _, _ = _case(_SPLITS.index(split), family, int(index))
    return {"files": files, "web": None}


def development_case(case_id):
    split, family, variant = case_id.split(":")
    index = int(variant)
    if not 0 <= index < 3 or family not in {"long-context", "workspace"}:
        raise ValueError(f"Unknown development case {case_id}")
    if split == "fresh" and family == "long-context":
        return _context(1, index, Random(818_461 + index), fresh=True)
    if split in {"train", "val"}:
        return _case(_SPLITS.index(split), family, index)
    raise ValueError(f"Unknown development case {case_id}")


def rows():
    for split_index, split in enumerate(_SPLITS):
        for family in ("long-context", "workspace"):
            for index in range(3):
                case_id = f"{split}:{family}:{index}"
                _, task, verifier = _case(split_index, family, index)
                yield {
                    "id": case_id,
                    "lineage": f"fleet-challenge-v1:{case_id}",
                    "benchmark": "fleet-challenge-v1",
                    "family": family,
                    "split": split,
                    "fixture_id": case_id,
                    "task": task,
                    "verifier": verifier,
                    "enable_spawn_agent": True,
                }


if __name__ == "__main__":
    for row in rows():
        print(json.dumps(row, ensure_ascii=False))
