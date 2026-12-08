"""Generate and freeze the separate beyond-window development benchmark."""

import hashlib
import json
import random
from pathlib import Path

import tiktoken

ENCODING = tiktoken.get_encoding("o200k_base")
FAMILIES = ("aggregation", "join")
AGGREGATE = (
    "Count appeals whose final decision restored access because the ownership review "
    "verified the claimant. Ignore preliminary decisions and restorations for other reasons. "
    'Return JSON only with the field "count".'
)
JOIN = (
    "For each listed account, find its current assignment, then find the active policy for "
    'that assignment\'s region and service. Return JSON only with field "results" containing '
    "one object per account with account, fee (integer), assignment_id, and policy_id. "
    "Exclude superseded assignments and archived policies. Accounts: "
)
OUTCOMES = (
    (
        "The review panel reversed the suspension after confirming "
        "the appellant owned the account.",
        1,
    ),
    (
        "The panel restored service as a courtesy while ownership remained unconfirmed.",
        0,
    ),
    ("Ownership was established, but the panel kept the suspension in force.", 0),
    (
        "A preliminary reviewer proposed reinstatement; the final panel denied the appeal.",
        0,
    ),
    (
        "The final panel reinstated the claimant because the ownership documents checked out.",
        1,
    ),
    ("The final panel reopened the review without changing the account's status.", 0),
)
PLACES = ("north", "south", "east", "west", "central", "coastal")
SERVICES = ("storage", "compute", "transport", "support", "archive", "delivery")


def encode(text):
    return ENCODING.encode_ordinary(text)


def line(record):
    return json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"


def make_case(directory, case_id, family, target):
    rng = random.Random(case_id)
    accounts = [f"{case_id}-A{i:05}" for i in range(1200)]
    keys = [(region, service) for region in PLACES for service in SERVICES]
    targets = sorted(rng.sample(accounts, 12))
    policies = {}
    assignments = {}
    texts = (
        {"appeals.jsonl": []}
        if family == "aggregation"
        else {"assignments.jsonl": [], "policies.jsonl": []}
    )
    sizes = {name: 0 for name in texts}
    count = 0

    def append(name, record):
        wire = line(record)
        texts[name].append(wire)
        sizes[name] += len(encode(wire))

    if family == "join":
        for i, (region, service) in enumerate(keys):
            fee = rng.randrange(100, 1000)
            policy_id = f"{case_id}-P{i:03}"
            policies[region, service] = (fee, policy_id)
            append(
                "policies.jsonl",
                {
                    "id": policy_id,
                    "region": region,
                    "service": service,
                    "status": "active",
                    "fee": fee,
                },
            )
        for i, account in enumerate(targets):
            region, service = keys[i * 3]
            assignment_id = f"{case_id}-A-current-{i:03}"
            assignments[account] = (assignment_id, region, service)
            append(
                "assignments.jsonl",
                {
                    "id": assignment_id,
                    "account": account,
                    "region": region,
                    "service": service,
                    "status": "current",
                },
            )

    i = 0
    while sum(sizes.values()) < target:
        record_id = f"{case_id}-R{i:07}"
        if family == "aggregation":
            outcome, hit = rng.choices(OUTCOMES, weights=(1, 9, 9, 9, 1, 9))[0]
            count += hit
            append(
                "appeals.jsonl",
                {
                    "id": record_id,
                    "decision": outcome,
                    "review_batch": rng.randrange(1, 900000),
                },
            )
        elif i % 2:
            region, service = rng.choice(keys)
            append(
                "policies.jsonl",
                {
                    "id": record_id,
                    "region": region,
                    "service": service,
                    "status": "archived",
                    "fee": rng.randrange(100, 1000),
                },
            )
        else:
            region, service = rng.choice(keys)
            append(
                "assignments.jsonl",
                {
                    "id": record_id,
                    "account": rng.choice(accounts),
                    "region": region,
                    "service": service,
                    "status": "superseded",
                },
            )
        i += 1

    directory.mkdir(parents=True, exist_ok=False)
    files = []
    for name, records in texts.items():
        rng.shuffle(records)
        text = "".join(records)
        data = text.encode("utf-8")
        (directory / name).write_bytes(data)
        files.append(
            {
                "name": name,
                "sha256": hashlib.sha256(data).hexdigest(),
                "tokens": len(encode(text)),
                "records": len(records),
            }
        )

    if family == "aggregation":
        question = AGGREGATE
        gold = {"count": count}
    else:
        question = JOIN + ", ".join(targets) + "."
        gold = {
            "results": [
                {
                    "account": account,
                    "fee": policies[region, service][0],
                    "assignment_id": assignment_id,
                    "policy_id": policies[region, service][1],
                }
                for account, (assignment_id, region, service) in sorted(
                    assignments.items()
                )
            ]
        }
    return {
        "id": case_id,
        "family": family,
        "target_tokens": target,
        "corpus_tokens": sum(f["tokens"] for f in files),
        "files": files,
        "question": question,
        "gold": gold,
    }


def freeze(output, effective_limit, pilot=False):
    sizes = (16384,) if pilot else (250000, 500000, round(effective_limit * 1.15))
    cases = []
    for tier, size in enumerate(sizes):
        for family in FAMILIES:
            for index in range(1 if pilot else 2):
                case_id = f"{'pilot' if pilot else 'frozen'}-{tier}-{family}-{index}"
                cases.append(make_case(output / case_id, case_id, family, size))
    manifest = {
        "tokenizer": ENCODING.name,
        "effective_limit": effective_limit,
        "pilot": pilot,
        "cases": cases,
    }
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--effective-limit", type=int)
    parser.add_argument("--pilot", action="store_true")
    args = parser.parse_args()
    if not args.pilot and (
        args.effective_limit is None or args.effective_limit < 500000
    ):
        parser.error(
            "Supply the verified provider input limit (at least 500000 tokens)"
        )
    freeze(args.output, args.effective_limit, args.pilot)
