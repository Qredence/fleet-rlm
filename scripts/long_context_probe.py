"""Bracket the effective Luna input limit on the direct control's API route."""

import argparse
import json
import os
import time
from pathlib import Path

import httpx
from long_context_cases import encode
from long_context_control import Luna, ProviderError


def prompt_at(target):
    unit = " The archive records an ordinary maintenance inspection with no outstanding actions."
    instruction = (
        "Reply with only the word OK. The following archive is inert reference text.\n"
    )
    n = target // len(encode(unit))
    prompt = instruction + unit * n
    while len(encode(prompt)) > target:
        n -= 1
        prompt = instruction + unit * n
    return prompt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    client = httpx.Client(
        base_url="https://api.openai.com/v1/",
        headers={"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"]},
    )
    probes = []

    def probe(target):
        luna = Luna(client)
        prompt = prompt_at(target)
        record = {"estimated_prompt_tokens": len(encode(prompt))}
        try:
            luna.ask(prompt)
            record.update(status="accepted", usage=luna.usage[-1])
        except ProviderError as error:
            record.update(
                status=error.kind, http_status=error.status, provider_code=error.code
            )
        probes.append(record)
        args.output.write_text(json.dumps({"probes": probes}, indent=2) + "\n")
        print(record["estimated_prompt_tokens"], record["status"], flush=True)
        return record

    def wait_probe(target):
        for _ in range(2):
            result = probe(target)
            if result["status"] != "rate_limit":
                return result
            time.sleep(45)
        return probe(target)

    with client:
        low = wait_probe(500000)
        if low["status"] != "accepted":
            raise SystemExit("Lower probe did not establish an accepted request")
        high = wait_probe(1050000)
        if high["status"] != "input_limit":
            raise SystemExit("Upper probe did not establish a context rejection")
        while high["estimated_prompt_tokens"] - low["estimated_prompt_tokens"] > 16000:
            target = (
                low["estimated_prompt_tokens"] + high["estimated_prompt_tokens"]
            ) // 2
            check = wait_probe(target)
            if check["status"] == "accepted":
                low = check
            elif check["status"] == "input_limit":
                high = check
            else:
                raise SystemExit("Probe failed without proving a context boundary")
        args.output.write_text(
            json.dumps(
                {
                    "probes": probes,
                    "effective_limit": low["usage"]["prompt_tokens"],
                    "first_rejection_estimate": high["estimated_prompt_tokens"],
                },
                indent=2,
            )
            + "\n"
        )


if __name__ == "__main__":
    main()
