"""Run fresh direct and fixed chunking Luna controls on frozen long-context cases."""

import argparse
import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from long_context_cases import encode

MODEL = "gpt-6-luna"
CAP = 8192
CHUNK = 32000


class BudgetExhausted(Exception):
    pass


class ProviderError(Exception):
    def __init__(self, kind, status=None, code=None):
        self.kind, self.status, self.code = kind, status, code


def estimate_input(payload):
    return len(encode(json.dumps(payload, ensure_ascii=False))) + 128


class Budget:
    def __init__(self, corpus_tokens):
        self.limit = 3 * corpus_tokens
        self.deadline = time.monotonic() + 1800
        self.pending_input = self.pending_output = 0
        self.requests = self.input_tokens = self.output_tokens = self.cached_tokens = 0

    def admit(self, estimate, reserve=CAP):
        if (
            time.monotonic() >= self.deadline
            or self.requests >= 128
            or self.input_tokens + self.pending_input + estimate > self.limit
            or self.output_tokens + self.pending_output + reserve > 512000
        ):
            raise BudgetExhausted()
        self.requests += 1
        self.pending_input += estimate
        self.pending_output += reserve

    def reconcile(self, estimate, usage, reserve=CAP):
        self.pending_input -= estimate
        self.pending_output -= reserve
        self.input_tokens += usage["prompt_tokens"] if usage else estimate
        self.output_tokens += usage["completion_tokens"] if usage else reserve
        if usage:
            self.cached_tokens += (usage.get("prompt_tokens_details") or {}).get(
                "cached_tokens", 0
            )
        if self.input_tokens > self.limit or self.output_tokens > 512000:
            raise BudgetExhausted()


class Luna:
    def __init__(self, client, budget=None):
        self.client, self.budget = client, budget
        self.requests = 0
        self.usage = []
        self.request_ids = []
        self.lock = threading.Lock()

    def ask(self, prompt):
        payload = {
            "model": MODEL,
            "reasoning_effort": "medium",
            "max_completion_tokens": CAP,
            "messages": [{"role": "user", "content": prompt}],
        }
        estimate = estimate_input(payload)
        with self.lock:
            if self.budget:
                self.budget.admit(estimate)
            self.requests += 1
        try:
            response = self.client.post(
                "chat/completions",
                json=payload,
                timeout=max(0.1, self.budget.deadline - time.monotonic())
                if self.budget
                else 1800,
            )
        except httpx.TimeoutException as exc:
            raise ProviderError("timeout") from exc
        except httpx.RequestError as exc:
            raise ProviderError("transport") from exc
        with self.lock:
            self.request_ids.append(response.headers.get("x-request-id"))
        if response.is_error:
            try:
                error = response.json().get("error", {})
            except ValueError:
                error = {}
            code = error.get("code")
            message = str(error.get("message", "")).lower()
            kind = (
                "input_limit"
                if code == "context_length_exceeded"
                or (response.status_code == 400 and "maximum context length" in message)
                else {
                    413: "request_size",
                    429: "rate_limit",
                    401: "authentication",
                }.get(response.status_code, "provider_error")
            )
            raise ProviderError(kind, response.status_code, code)
        data = response.json()
        if data["model"] != MODEL and not data["model"].startswith(MODEL + "-"):
            raise ProviderError("model_mismatch", response.status_code)
        usage = data.get("usage")
        with self.lock:
            self.usage.append(usage)
            if self.budget:
                self.budget.reconcile(estimate, usage)
        choice = data["choices"][0]
        if choice.get("finish_reason") == "length":
            raise ProviderError("completion_limit", response.status_code)
        return choice["message"]["content"] or ""


def verified_files(directory, case):
    files = {}
    for entry in case["files"]:
        path = directory / case["id"] / entry["name"]
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise ValueError(f"Frozen source hash differs for {path}")
        files[entry["name"]] = data.decode()
    return files


def chunks(text):
    batch, size = [], 0
    for row in text.splitlines(keepends=True):
        tokens = len(encode(row))
        if tokens > CHUNK:
            raise ValueError("A source record exceeds the chunk size")
        if batch and size + tokens > CHUNK:
            yield "".join(batch)
            batch, size = [], 0
        batch.append(row)
        size += tokens
    if batch:
        yield "".join(batch)


def pairs_by_key(records, key):
    unique = {}
    for row in records:
        identifier = key(row)
        if identifier in unique and unique[identifier] != row:
            raise ValueError("Conflicting extraction for the same key")
        unique[identifier] = row
    return unique


def fixed(luna, case, files):
    aggregate = case["family"] == "aggregation"

    def extract(item):
        name, chunk = item
        instruction = (
            'Return a JSON object with "rows", an array of matching source ID strings.'
        )
        if not aggregate:
            records = (
                "current assignment records for the listed accounts"
                if name == "assignments.jsonl"
                else "active policy records"
            )
            instruction = (
                f'Return a JSON object with "rows", containing copies of {records}. '
                "Preserve all fields."
            )
        value = json.loads(
            luna.ask(
                case["question"]
                + "\nExtraction only. "
                + instruction
                + "\nFile: "
                + name
                + "\n"
                + chunk
            )
        )["rows"]
        if not isinstance(value, list):
            raise TypeError("Expected extraction array")
        source = {r["id"]: r for r in map(json.loads, chunk.splitlines())}
        if aggregate:
            if any(not isinstance(row, str) or row not in source for row in value):
                raise ValueError("Extraction returned invalid source IDs")
        elif any(
            not isinstance(row, dict) or source.get(row.get("id")) != row
            for row in value
        ):
            raise ValueError("Extracted records must match their sources")
        return value

    work = ((name, chunk) for name, text in files.items() for chunk in chunks(text))
    with ThreadPoolExecutor(max_workers=4) as pool:
        extracted = [row for result in pool.map(extract, work) for row in result]
    if case["family"] == "aggregation":
        return {"count": len(set(extracted))}
    unique = pairs_by_key(extracted, lambda row: row["id"])
    current = pairs_by_key(
        (r for r in unique.values() if r["status"] == "current"), lambda r: r["account"]
    )
    active = pairs_by_key(
        (r for r in unique.values() if r["status"] == "active"),
        lambda r: (r["region"], r["service"]),
    )
    targets = case["question"].split("Accounts: ", 1)[1].rstrip(".").split(", ")
    results = []
    for account in targets:
        assignment = current[account]
        policy = active[(assignment["region"], assignment["service"])]
        results.append(
            {
                "account": account,
                "fee": policy["fee"],
                "assignment_id": assignment["id"],
                "policy_id": policy["id"],
            }
        )
    return {"results": results}


def exact_score(case, answer):
    if case["family"] == "join":
        answer = {"results": sorted(answer["results"], key=lambda row: row["account"])}
    elif type(answer.get("count")) is not int:
        return 0
    return int(answer == case["gold"])


def run_case(client, case, files, arm, repeat):
    budget = Budget(case["corpus_tokens"]) if arm == "fixed" else None
    luna = Luna(client, budget)
    start = time.monotonic()
    answer = None
    result = {
        "id": case["id"],
        "arm": arm,
        "repeat": repeat,
        "score": 0,
        "status": "scored",
    }
    try:
        if arm == "direct":
            inline = "\n".join(f"File: {name}\n{text}" for name, text in files.items())
            text = luna.ask(inline + "\n" + case["question"]).strip()
            fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
            answer = json.loads(fence[1] if fence else text)
        else:
            answer = fixed(luna, case, files)
        result["score"] = exact_score(case, answer)
    except BudgetExhausted:
        result["status"] = "budget_exhausted"
    except ProviderError as error:
        result.update(
            status=error.kind, http_status=error.status, provider_code=error.code
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        result["status"] = "invalid_answer"
    return dict(
        result,
        answer=answer,
        requests=luna.requests,
        usage=luna.usage,
        request_ids=luna.request_ids,
        elapsed_ms=round((time.monotonic() - start) * 1000),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--arm", choices=("direct", "fixed"), required=True)
    parser.add_argument("--pace-seconds", type=float, default=0)
    args = parser.parse_args()
    manifest = json.loads((args.directory / "manifest.json").read_text())
    output = args.directory / (args.arm + ".jsonl")
    completed = set()
    if output.exists():
        completed = {
            (r["id"], r["repeat"])
            for r in map(json.loads, output.read_text().splitlines())
        }
    with (
        httpx.Client(
            base_url="https://api.openai.com/v1/",
            headers={"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"]},
        ) as client,
        output.open("a") as log,
    ):
        for repeat in range(1, 2 if manifest["pilot"] else 3):
            for case in manifest["cases"]:
                if (case["id"], repeat) in completed:
                    continue
                files = verified_files(args.directory, case)
                result = run_case(client, case, files, args.arm, repeat)
                log.write(json.dumps(result) + "\n")
                log.flush()
                print(case["id"], repeat, result["status"], flush=True)
                if args.pace_seconds and not manifest["pilot"]:
                    scale = (
                        min(1.0, case["corpus_tokens"] / 850000)
                        if args.arm == "direct"
                        else 1.0
                    )
                    time.sleep(args.pace_seconds * scale)


if __name__ == "__main__":
    main()
