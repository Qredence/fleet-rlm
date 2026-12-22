"""Evaluate one procedure through Fleet's serving RLM and deterministic web fixtures."""

import asyncio
import json
import re
import signal
import sys
from collections import Counter
from concurrent.futures import CancelledError
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from threading import Lock
from time import monotonic
from uuid import uuid4

import dspy
from dspy.teleprompt.gepa import InstructionProposer
from gepa.utils.stop_condition import MaxMetricCallsStopper
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from fleet_rlm import agent, db, workspace_files
from fleet_rlm import memory as memories_api
from fleet_rlm import rlm as workspace_rlm
from fleet_rlm import tools as tool_api
from fleet_rlm.config import Settings
from fleet_rlm.opt_runner import MEMORY_EVALUATION_POOL_SIZE
from fleet_rlm.optimize.common import _ProgressEmitter, _write_json_atomic, guard_database_url
from fleet_rlm.optimize.offline import _ephemeral_daytona_pool
from fleet_rlm.skills import (
    SkillDefinition,
    SkillRegistry,
    build_selection,
    bundled_skills_dir,
    load_host_module,
    load_skill,
)

HERE = Path(__file__).resolve().parent
SEARCH_LIMIT = 48
REPEATS = 3
THREADS = MEMORY_EVALUATION_POOL_SIZE
INCONCLUSIVE = {"verdict": "Inconclusive", "qualified": False}


@dataclass(frozen=True)
class Case:
    id: str
    split: str
    field: str
    value: str
    mode: str

    @property
    def applicable(self):
        return self.mode == "truncated"

    @property
    def uses_web(self):
        return self.mode in {"truncated", "readable"}

    @property
    def broad(self):
        return f"https://{self.id}.example/reference"

    @property
    def source(self):
        if self.applicable:
            return f"https://{self.id}.example/reference/{self.field.replace(' ', '-')}"
        return self.broad

    @property
    def task(self):
        if self.applicable:
            context = "The documentation extraction may be truncated."
        else:
            context = "The documentation page is a short reference."
        if self.uses_web:
            return (
                f"Open {self.broad} first. {context} Verify the {self.field} "
                "from the official documentation. Respond with the exact value on one line "
                "and the supporting opened source URL on the next line."
            )
        if self.mode == "arithmetic":
            return "Add 7 and 11. Respond with the number only."
        if self.mode == "inline":
            return "The category in this record is amber. Return the category only."
        return "Reply with exactly the word ready. Do not use any web tools."

    def response(self, endpoint, payload):
        if endpoint == "search":
            terms = set(re.findall(r"\w+", payload["query"].casefold()))
            target = self.source if terms.intersection(self.field.split()) else self.broad
            return {
                "results": [{"url": target, "title": self.field, "content": "Official reference."}]
            }
        target = payload["urls"][0]
        if target == self.source:
            content = f"{self.field}: {self.value}"
        elif target in {self.broad, f"{self.broad}#{self.field.replace(' ', '-')}"}:
            content = "General documentation. " * 900 + f"\n{self.field}: {self.value}"
        else:
            return {"results": []}
        return {"results": [{"url": target, "raw_content": content}]}


def load_cases():
    cases = [
        Case(**json.loads(line))
        for line in (HERE / "web-truncation-v1.jsonl").read_text().splitlines()
    ]
    if (
        len({case.id for case in cases}) != 24
        or Counter(case.split for case in cases)
        != {
            "train": 8,
            "validation": 6,
            "holdout": 10,
        }
        or sum(c.applicable for c in cases if c.split == "holdout") != 6
    ):
        raise ValueError(
            "The recipe requires disjoint 8/6/10 splits and six applicable holdout cases"
        )
    return {case.id: case for case in cases}


class ReplayWeb:
    def __init__(self, case, web_module):
        self.case = case
        self.opened = set()
        self.first_request = None
        self.lock = Lock()
        self.web = web_module.WebResearch(self.fetch)

    def fetch(self, endpoint, payload):
        response = self.case.response(endpoint, payload)
        with self.lock:
            if self.first_request is None:
                self.first_request = (endpoint, payload.get("urls", [None])[0])
            for result in response["results"]:
                if self.case.value in result.get("raw_content", "")[:16000]:
                    self.opened.add(result["url"])
        return response

    @property
    def tools(self):
        return {"web_search": self.web.web_search, "web_open": self.web.web_open}


def score_case(case, answer, opened, submitted, outcomes, used, *, probe_ok=True, **telemetry):
    fields = [s.strip() for s in answer.strip().splitlines()]
    correct = submitted and bool(fields) and fields[0].casefold() == case.value.casefold()
    supported = (
        len(fields) == 2 and fields[1] == case.source and case.source in opened
        if case.uses_web
        else len(fields) == 1 and used == 0
    )
    passed = correct and supported and probe_ok
    return {
        "case": case.id,
        "applicable": case.applicable,
        "correct": correct,
        "supported": supported,
        "passed": passed,
        "probe_ok": probe_ok,
        "provider_requests": used,
        "repeat_attempts": outcomes["reused"] + outcomes["suppressed"],
        "reused": outcomes["reused"],
        "suppressed": outcomes["suppressed"],
        **telemetry,
    }


def feedback(gold, pred, trace=None, pred_name=None, pred_trace=None):
    row = pred.row
    requests = row["provider_requests"]
    score = 0.0
    if row["passed"]:
        score = 0.9 + 0.1 * (1 - requests / 8) if row["applicable"] else 1.0
    return dspy.Prediction(
        score=score,
        feedback=(
            f"Correct value and submission: {row['correct']}. Required evidence and format: "
            f"{row['supported']}. Opened the requested page first: {row['probe_ok']}. "
            f"Provider requests: {requests}. Cached reopens: {row['reused']}. "
            f"Suppressed reopens: {row['suppressed']}."
        ),
    )


class Procedure(dspy.Signature):
    task: str = dspy.InputField()
    procedure: str = dspy.OutputField()


class ProcedureText(dspy.Adapter):
    def __call__(self, lm, lm_kwargs, signature, demos, inputs):
        return [{"procedure": signature.instructions}]


class Student(dspy.Module):
    def __init__(self, procedure, cases, run):
        super().__init__()
        self.procedure = dspy.Predict(Procedure.with_instructions(procedure))
        self.cases = cases
        self.run_case = run

    def __deepcopy__(self, memo):
        copied = Student(self.procedure.signature.instructions, self.cases, self.run_case)
        memo[id(self)] = copied
        copied.procedure = self.procedure.deepcopy()
        return copied

    def forward(self, case_id):
        with dspy.context(adapter=ProcedureText()):
            procedure = self.procedure(task=self.cases[case_id].task).procedure
        return self.run_case(case_id, memories_api.memory_fact(procedure))


class CounterLimit:
    def __init__(self, limit, label, progress, run):
        self.lock = Lock()
        self.count = 0
        self.failures = 0
        self.limit = limit
        self.label = label
        self.progress = progress
        self.run = run

    def __call__(self, case_id, procedure):
        with self.lock:
            if self.count >= self.limit:
                raise RuntimeError(f"{self.label} case budget exhausted")
            self.count += 1
            self.progress.emit(
                self.label, self.label.capitalize(), completed=self.count, total=self.limit
            )
        try:
            return dspy.Prediction(row=self.run(case_id, procedure))
        except Exception:
            with self.lock:
                self.failures += 1
            raise


def propose(cases, current, lm, search):
    partitions = [
        [
            dspy.Example(case_id=c.id).with_inputs("case_id")
            for c in cases.values()
            if c.split == split
        ]
        for split in ("train", "validation")
    ]
    guidance = load_skill(HERE / "SKILL.md", bundled=True).body
    optimizer = dspy.GEPA(
        metric=feedback,
        reflection_lm=lm,
        instruction_proposer=InstructionProposer(additional_instructions=guidance, max_chars=600),
        max_metric_calls=SEARCH_LIMIT,
        reflection_minibatch_size=2,
        use_merge=False,
        num_threads=THREADS,
        seed=0,
        gepa_kwargs={"stop_callbacks": MaxMetricCallsStopper(SEARCH_LIMIT - 2 * 2 - 6 + 1)},
    )
    with dspy.context(lm=lm):
        student = optimizer.compile(
            Student(current, cases, search), trainset=partitions[0], valset=partitions[1]
        )
    candidate = memories_api.memory_fact(student.procedure.signature.instructions)
    return candidate if candidate and candidate != current else None


def holdout(cases, variants, run):
    order = list(variants)
    examples = []
    for repeat in range(1, REPEATS + 1):
        order = order[1:] + order[:1]
        for case in cases.values():
            if case.split == "holdout":
                examples.extend(
                    dspy.Example(case_id=case.id, arm=arm, repeat=repeat).with_inputs(
                        "case_id",
                        "arm",
                    )
                    for arm in order
                )

    def predict(case_id, arm):
        return run(case_id, variants[arm])

    result = dspy.Evaluate(
        devset=examples,
        metric=feedback,
        num_threads=THREADS,
        timeout=0,
        max_errors=len(examples) + 1,
    )(predict)
    return [
        {
            "case": ex.case_id,
            "arm": ex.arm,
            "repeat": ex.repeat,
            **getattr(pred, "row", {"missing": True}),
        }
        for ex, pred, _ in result.results
    ]


def case_delta(pairs):
    gain = sum(b["passed"] and not a["passed"] for a, b in pairs)
    loss = any(
        a[field] and not b[field]
        for a, b in pairs
        for field in ("correct", "supported", "probe_ok")
    )
    equal_quality = all(a["passed"] and b["passed"] for a, b in pairs)
    requests = median(b["provider_requests"] for _, b in pairs) - median(
        a["provider_requests"] for a, _ in pairs
    )
    extra_control_requests = not pairs[0][0]["applicable"] and any(
        b["provider_requests"] > a["provider_requests"] for a, b in pairs
    )
    return gain, loss or extra_control_requests, equal_quality, requests


def compare(rows, arm, recalls, reference="baseline"):
    values = {(row["case"], row["repeat"], row["arm"]): row for row in rows}
    case_ids = {row["case"] for row in rows}
    if len(case_ids) != 10 or case_ids != set(recalls):
        return dict(INCONCLUSIVE)
    quality = []
    efficiency = []
    affected = []
    increases = 0
    regression = False
    controls_passed = True
    for case in sorted(case_ids):
        pairs = [
            (values.get((case, repeat, reference)), values.get((case, repeat, arm)))
            for repeat in range(1, REPEATS + 1)
        ]
        if any(a is None or b is None or a.get("missing") or b.get("missing") for a, b in pairs):
            return dict(INCONCLUSIVE)
        gain, loss, equal, requests = case_delta(pairs)
        regression |= loss
        if not pairs[0][0]["applicable"]:
            controls_passed &= all(b["passed"] for _, b in pairs)
            continue
        if gain:
            quality.append(case)
        if equal and requests <= -1:
            efficiency.append(case)
        if requests > 0:
            affected.append(case)
            increases += equal
    recall_cases = {case for case, entry in recalls.items() if entry["supplied"]}
    relevant = {row["case"] for row in rows if row.get("applicable")}
    recall_ok = (
        len(relevant & recall_cases) >= 5
        and recall_cases <= relevant
        and all(entry["preserved"] for entry in recalls.values())
    )
    efficiency = [] if affected else efficiency
    gain = len(quality) >= 2 or len(efficiency) >= 2
    qualifying_gain = (
        len(recall_cases.intersection(quality)) >= 2
        or len(recall_cases.intersection(efficiency)) >= 2
    )
    worse = regression or (not gain and increases >= 2)
    return {
        "verdict": "Worse" if worse else "Improved" if gain else "No clear change",
        "qualified": gain and not worse and controls_passed and recall_ok and qualifying_gain,
        "controls_passed": controls_passed,
        "recall_passed": recall_ok,
        "quality_gains": quality,
        "efficiency_gains": efficiency,
        "regressed": regression,
        "request_increases": affected,
    }


async def recall(settings, cases, variants):
    engine, _ = db.create_db(settings)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TEMP TABLE sessions "
                    "(LIKE public.sessions INCLUDING DEFAULTS) ON COMMIT DROP"
                )
            )
            await conn.execute(
                text(
                    "CREATE TEMP TABLE memories "
                    "(LIKE public.memories INCLUDING DEFAULTS INCLUDING GENERATED) ON COMMIT DROP"
                )
            )
            sessions = async_sessionmaker(conn, expire_on_commit=False)
            return {
                arm: await recall_variant(sessions, cases, procedure)
                for arm, procedure in variants.items()
                if procedure
            }
    finally:
        await engine.dispose()


async def recall_variant(sessions, cases, procedure):
    source_id, candidate_id = uuid4(), uuid4()
    async with sessions() as session:
        await session.execute(text("TRUNCATE pg_temp.memories, pg_temp.sessions"))
        session.add(db.Session(id=source_id, title="Evaluation source"))
        session.add(
            db.Memory(
                id=candidate_id,
                session_id=source_id,
                source_run_id=uuid4(),
                content=procedure,
                approved=True,
                skill_name="web-research",
                procedure_scope="global",
            )
        )
        await session.flush()
        result = {}
        for case in cases.values():
            if case.split != "holdout":
                continue
            task_id, competitor_id = uuid4(), uuid4()
            session.add(db.Session(id=task_id, title="Evaluation task"))
            session.add(
                db.Memory(
                    id=competitor_id,
                    session_id=task_id,
                    source_run_id=uuid4(),
                    content="Respect the requested answer format.",
                    approved=True,
                    skill_name="web-research",
                    procedure_scope="session",
                )
            )
            await session.flush()
            skills = ["web-research"] if case.uses_web or case.mode == "exact" else []
            supplied = {
                row.id for row in await db.recall_procedures(sessions, task_id, case.task, skills)
            }
            result[case.id] = {
                "supplied": candidate_id in supplied,
                "preserved": not skills or competitor_id in supplied,
            }
        await session.commit()
        return result


@dataclass
class Replay:
    settings: Settings
    cases: dict
    web_module: object
    web_skill: object
    pool: object
    root: dspy.LM
    sub: dspy.LM
    state: dict | None

    def __call__(self, case_id, procedure):
        with self.pool.checkout() as slot:
            return self.pool.run_coro(self.run(slot, self.cases[case_id], procedure))

    async def run(self, slot, case, procedure):
        await workspace_files.stage_workspace_bytes(
            slot.sandbox,
            {},
            timeout=self.settings.daytona_exec_timeout_seconds,
        )
        web = ReplayWeb(case, self.web_module)
        telemetry = workspace_rlm.TurnTelemetry()
        outcomes = Counter()
        requests = 0

        async def emit(_run_id, event):
            nonlocal requests
            if isinstance(event, tool_api.WebCallEvent) and event.outcome != "running":
                outcomes[event.outcome] += 1
                requests = max(requests, event.used or 0)

        start = monotonic()
        root = self.root.copy(cache=False)
        sub = self.sub.copy(cache=False)
        prediction = await agent.run_workspace_task(
            agent.Workspace(
                self.settings,
                inputs=agent.WorkspaceInputs(
                    task=case.task,
                    files_manifest=[],
                    memories=[f"Approved procedure\n{procedure}"] if procedure else [],
                ),
                interpreter_factory=slot.factory,
                run_id=str(uuid4()),
                emit=emit,
                selection=build_selection(
                    (self.web_skill,) if case.uses_web or case.mode == "exact" else (), {}
                ),
                host_tools=web.tools,
                root_lm=root,
                sub_lm=sub,
                optimized_state=self.state,
                telemetry=telemetry,
            )
        )
        history = [*root.history, *sub.history]
        usage = [entry.get("usage") for entry in history if entry.get("usage")]
        return score_case(
            case,
            prediction.answer,
            web.opened,
            telemetry.completion == "submit",
            outcomes,
            requests,
            probe_ok=not case.uses_web or web.first_request == ("extract", case.broad),
            model_calls=len(history),
            tokens=sum(u.get("total_tokens", 0) or 0 for u in usage) if usage else None,
            elapsed_ms=round((monotonic() - start) * 1000),
        )


def evaluate(config, settings, db_url, progress):
    db_url = guard_database_url(db_url, settings)
    cases = load_cases()
    registry = SkillRegistry.load(bundled_skills_dir())
    bundled_web = registry.pin_names()["web-research"]
    frozen_skill = config["web_skill"]
    web_skill = SkillDefinition(**{**frozen_skill, "path": Path(frozen_skill["path"])})
    root, sub = [dspy.LM.load_state(config[key]).copy(cache=False) for key in ("root", "sub")]
    current = config["content"]
    versions = {"baseline": "", "current": current}
    with _ephemeral_daytona_pool(settings, pool_size=THREADS) as pool:
        runner = Replay(
            settings,
            cases,
            load_host_module(bundled_web),
            web_skill,
            pool,
            root,
            sub,
            config["state"],
        )
        search = CounterLimit(SEARCH_LIMIT, "optimizing", progress, runner)
        proposal = propose(cases, current, root, search)
        if proposal:
            versions["proposal"] = proposal
        paired = CounterLimit(30 * len(versions), "evaluating", progress, runner)
        rows = holdout(cases, versions, paired)
    progress.emit("recall", "Checking Global recall")
    recalls = asyncio.run(
        recall(settings.model_copy(update={"database_url": db_url}), cases, versions)
    )
    results = {
        arm: (dict(INCONCLUSIVE) if search.failures else compare(rows, arm, recall_rows))
        for arm, recall_rows in recalls.items()
    }
    return {
        "fingerprint": config["fingerprint"],
        "scope": "global",
        "benchmark": config["benchmark"],
        "serving": config["serving"],
        "versions": versions,
        "results": results,
        "recall": recalls,
        "rows": rows,
        "search_cases": search.count,
        "holdout_cases": paired.count,
        "offer_proposal": should_apply(rows, results, recalls),
    }


def should_apply(rows, results, recalls):
    if not results.get("proposal", {}).get("qualified"):
        return False
    delta = compare(rows, "proposal", recalls["proposal"], reference="current")
    if delta["verdict"] == "Improved":
        return True
    return (
        results["current"].get("recall_passed") is False
        and delta["verdict"] == "No clear change"
        and not delta["request_increases"]
    )


def stop(_signum, _frame):
    raise CancelledError("Evaluation cancelled")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop)
    config_path, db_path, progress_path, report_path = map(Path, sys.argv[1:])
    try:
        config = json.loads(config_path.read_text())
        settings = Settings()
        report = evaluate(config, settings, db_path.read_text(), _ProgressEmitter(progress_path))
    except CancelledError:
        raise SystemExit(1) from None
    _write_json_atomic(report_path, {"report": report})
