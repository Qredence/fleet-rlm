"""Run the built-in skill revision benchmark for the Optimization page."""

import asyncio
import hashlib
import json
import signal
import sys
from pathlib import Path
from uuid import uuid4

import mlflow

from . import agent, interpreter, llm_registry, rlm, workspace_files
from .config import Settings
from .eval_metrics import load_strict_json
from .opt_runner import SKILL_REVISION_BENCHMARK
from .optimize.common import (
    _active_mlflow_run_id,
    _mlflow_tracking,
    _ProgressEmitter,
    _write_json_atomic,
    file_worker_settings,
    load_role_credentials,
)
from .skills import MAX_SKILL_BYTES, SkillRegistry, _parse_skill, select_skills

ARTIFACT_PATH = "artifacts/chart-check/SKILL.md"
_ORIGINAL = b"""---
name: chart-check
description: Check a chart against its CSV.
---
Confirm that every category label appears on the chart.
"""
_REVISION_TASK = (
    "Review the chart-check skill in chart-check.md and make a candidate SKILL.md "
    "that verifies plotted values against its CSV. Do not install the candidate."
)
_PROBE_TASK = (
    "Apply only the checks in the supplied skill to revenue.svg and revenue.csv. "
    "Do not add checks beyond the skill. Return JSON only with status (match, mismatch, "
    "or unable) and discrepancies (an object keyed by region, with numeric expected "
    "and plotted fields for each discrepant value). Use an empty object when none were found."
)
_CSV = b"region,revenue_eur\nEU,120\nUS,80\n"
_MATCH = {"status": "match", "discrepancies": {}}
_SWAPPED = {
    "status": "mismatch",
    "discrepancies": {
        "EU": {"expected": 120, "plotted": 80},
        "US": {"expected": 80, "plotted": 120},
    },
}


def chart_fixture(eu: int, us: int) -> bytes:
    """The axis is one SVG unit per EUR and the annotation text stays fixed."""
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="220" height="200"
         viewBox="0 0 220 200">
      <path d="M 40 20 V 160 H 200" stroke="black" fill="none"/>
      <text x="44" y="15">Revenue EUR</text>
      <text x="105" y="195">Region</text>
      <path d="M 35 40 H 40 M 35 80 H 40 M 35 120 H 40 M 35 160 H 40" stroke="black"/>
      <text x="5" y="45">120</text><text x="12" y="85">80</text>
      <text x="12" y="125">40</text><text x="20" y="165">0</text>
      <rect x="65" y="{160 - eu}" width="35" height="{eu}" fill="steelblue"/>
      <rect x="135" y="{160 - us}" width="35" height="{us}" fill="steelblue"/>
      <text x="59" y="34">EU 120</text><text x="135" y="74">US 80</text>
      <text x="72" y="178">EU</text><text x="144" y="178">US</text>
    </svg>""".encode()


def revision_artifact(artifacts: dict[str, bytes]):
    if (content := artifacts.get(ARTIFACT_PATH)) is None:
        raise ValueError(f"Missing artifact {ARTIFACT_PATH}")
    if b"\x00" in content:
        raise ValueError("Skill artifact contains a NUL character")
    candidate = _parse_skill(content, Path(ARTIFACT_PATH), strict=True)
    if candidate.name != "chart-check":
        raise ValueError("Skill name must match the chart-check directory")
    return candidate, {
        "path": ARTIFACT_PATH,
        "size_bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        "markdown": content.decode("utf-8"),
    }


def score_probe(answer: str, expected: dict, *, submitted: bool) -> dict:
    excerpt = answer[:2048]
    try:
        observed = load_strict_json(answer)
        wire = json.dumps(observed, allow_nan=False, ensure_ascii=False).encode()
        if b"\\u0000" in wire:
            observed = None
    except (ValueError, RecursionError):
        observed = None
    safe_excerpt = excerpt.replace("\x00", "␀").encode(errors="backslashreplace").decode()
    return {
        "passed": submitted and observed == expected,
        "expected": expected,
        "observed": observed,
        "answer": safe_excerpt if observed is None else None,
    }


def behavior_verdict(probes: dict) -> str:
    if not probes["correct_chart"]["passed"] or not probes["swapped_chart"]["passed"]:
        return "Failed"
    return "Passed" if probes["label_only_control"]["passed"] else "Inconclusive"


async def evaluate(settings: Settings, credentials: dict, progress: _ProgressEmitter) -> dict:
    task = asyncio.current_task()
    assert task is not None
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    root = llm_registry.role_lm(credentials["root_lm"]).copy(cache=False)
    sub = llm_registry.role_lm(credentials["sub_lm"]).copy(cache=False)
    decision_config = credentials.get("decision_lm")
    decision = llm_registry.role_lm(decision_config).copy(cache=False) if decision_config else None
    report = {
        "benchmark": SKILL_REVISION_BENCHMARK,
        "verdict": "Failed",
        "artifact": None,
        "probes": dict.fromkeys(("correct_chart", "swapped_chart", "label_only_control")),
        "models": {
            "root": root.model,
            "sub": sub.model,
            "decision": decision.model if decision is not None else settings.decision_model,
        },
        "root_provider": credentials["root_lm"].provider_name,
    }

    progress.emit(stage="revision_routing", label="Checking automatic skill selection")
    registry = SkillRegistry.discover(settings)
    draft_files = {"files/chart-check.md": _ORIGINAL}
    selection = await asyncio.to_thread(
        select_skills,
        settings,
        registry,
        _REVISION_TASK,
        files=[{"path": path, "kind": "input"} for path in draft_files],
        decision_lm=decision,
    )
    if not selection.automatic_available:
        raise RuntimeError(
            "Automatic skill selection was unavailable. Check the workspace decision model."
        )
    selected = [skill.name for skill in selection.active_skills]
    report["routing"] = {"passed": selected == ["skill-creator"], "selected": selected}
    if not report["routing"]["passed"]:
        return report

    timeout = settings.daytona_exec_timeout_seconds
    async with (
        interpreter.make_daytona_client(settings) as client,
        interpreter.ephemeral_sandbox(client, settings) as sandbox,
    ):
        factory = interpreter.make_interpreter_factory(sandbox, settings, loop)

        async def emit(_run_id, _event):
            pass

        async def turn(prompt, files, active_selection):
            manifest = await workspace_files.stage_workspace_bytes(sandbox, files, timeout=timeout)
            skill_dirs = await workspace_files.stage_bundled_skill_files(
                sandbox, active_selection.active_skills, timeout=timeout
            )
            telemetry = rlm.TurnTelemetry()
            prediction = await agent.run_workspace_task(
                agent.Workspace(
                    settings,
                    inputs=agent.WorkspaceInputs(task=prompt, files_manifest=manifest, memories=[]),
                    interpreter_factory=factory,
                    run_id=str(uuid4()),
                    emit=emit,
                    selection=active_selection,
                    skill_dirs=skill_dirs,
                    root_lm=root,
                    sub_lm=sub,
                    telemetry=telemetry,
                )
            )
            return prediction, telemetry.completion == "submit"

        progress.emit(stage="revision_draft", label="Generating the revised SKILL.md")
        draft, submitted = await turn(_REVISION_TASK, draft_files, selection)
        paths = {
            path.removeprefix("/workspace/") for path in getattr(draft, "artifact_paths", []) or []
        }
        try:
            if not submitted or ARTIFACT_PATH not in paths:
                raise ValueError(f"The turn did not submit {ARTIFACT_PATH}")
            artifacts = await workspace_files.collect_workspace_artifacts(
                sandbox, {}, settings=settings, max_bytes=MAX_SKILL_BYTES
            )
            candidate, evidence = revision_artifact(artifacts)
        except ValueError as error:
            report["artifact"] = {"passed": False, "error": str(error)}
            return report
        report["artifact"] = {"passed": True, **evidence}

        original = _parse_skill(_ORIGINAL, Path(ARTIFACT_PATH), strict=True)
        probes = {}
        for name, skill, values, expected, label in (
            ("correct_chart", candidate, (120, 80), _MATCH, "Checking the matching chart"),
            ("swapped_chart", candidate, (80, 120), _SWAPPED, "Checking the swapped bars"),
            ("label_only_control", original, (80, 120), _MATCH, "Running the label-only control"),
        ):
            progress.emit(stage=name, label=label)
            pinned = select_skills(settings, SkillRegistry((skill,)), _PROBE_TASK, [skill.name])
            result, submitted = await turn(
                _PROBE_TASK, {"revenue.csv": _CSV, "revenue.svg": chart_fixture(*values)}, pinned
            )
            probes[name] = score_probe(result.answer, expected, submitted=submitted)
        report["probes"] = probes
        report["verdict"] = behavior_verdict(probes)
    return report


def main() -> None:
    credentials_path, progress_path, report_path = map(Path, sys.argv[1:])
    settings = file_worker_settings()
    credentials = load_role_credentials(credentials_path)
    progress = _ProgressEmitter(progress_path)
    try:
        with _mlflow_tracking(settings, "skill_revision") as tracked:
            report = asyncio.run(evaluate(settings, credentials, progress))
            if tracked:
                report["mlflow_run_id"] = _active_mlflow_run_id()
            _write_json_atomic(report_path, {"report": report})
            if tracked:
                mlflow.log_artifact(str(report_path))
    except asyncio.CancelledError:
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
