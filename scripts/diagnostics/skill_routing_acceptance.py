"""Compare complete, cache-free skill sets on frozen implicit-routing holdouts."""

import argparse
import hashlib
import importlib.util
import inspect
import io
import json
import re
import subprocess
import sys
import tarfile
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import dspy

from fleet_rlm import skills
from fleet_rlm.config import Settings
from fleet_rlm.optimize.programs import skill_examples

ROOT = Path(__file__).resolve().parents[2]
DATASET = ROOT / "eval_datasets/skill_routing_implicit.jsonl"
INSTALLED = DATASET.parent / "skill_candidates/parcel-threshold-demo-1203/SKILL.md"


def incumbent_selector(ref: str, directory: Path):
    """Import that revision's whole package under another name."""
    source_path = "src/fleet_rlm"
    if subprocess.run(
        ["git", "cat-file", "-e", f"{ref}:{source_path}/__init__.py"],
        cwd=ROOT,
        stderr=subprocess.DEVNULL,
    ).returncode:
        source_path = "backend/src/fleet_rlm"
    archive = subprocess.run(
        ["git", "archive", ref, source_path],
        cwd=ROOT,
        capture_output=True,
        check=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as files:
        files.extractall(directory, filter="data")
    name, source = "incumbent_fleet_rlm", directory / source_path
    spec = importlib.util.spec_from_file_location(
        name, source / "__init__.py", submodule_search_locations=[str(source)]
    )
    package = importlib.util.module_from_spec(spec)
    sys.modules[name] = package
    spec.loader.exec_module(package)
    return importlib.import_module(f"{name}.skills").select_skills


def metrics(rows, arm):
    expected = sum(len(row["expected"]) for row in rows)
    found = sum(len(set(row["expected"]) & set(row[arm])) for row in rows)
    extras = sum(bool(set(row[arm]) - set(row["expected"])) for row in rows)
    exact = sum(set(row[arm]) == set(row["expected"]) for row in rows)
    return {
        "recall": found / expected,
        "extras": extras / len(rows),
        "exact": exact / len(rows),
    }


def apply_arm(select, settings, registry, ex, decision_lm, *, files=False):
    started = monotonic()
    try:
        extra = {"files": ex.workspace_files, "project": ex.project} if files else {}
        if ex.project and not files:
            extra = {"files": ex.workspace_files}
            if "project" in inspect.signature(select).parameters:
                extra["project"] = True
        pins = list(ex.pinned_skills)
        if not files and not ex.project:
            pins.extend(
                name
                for name in registry.pin_names()
                if re.search(rf"(?<![\w@])@{re.escape(name)}(?![\w-])", ex.raw_task)
            )
        selection = select(
            settings,
            registry,
            ex.raw_task,
            list(dict.fromkeys(pins)),
            prior_turns=ex.prior_turns,
            decision_lm=decision_lm,
            **extra,
        )
        if (files or ex.project) and not selection.automatic_available:
            raise RuntimeError("Decision model unavailable")
        return (
            [skill.name for skill in selection.active_skills],
            None,
            monotonic() - started,
        )
    except Exception as error:
        return [], type(error).__name__, monotonic() - started


def check_calibration(
    state: object, registry: skills.SkillRegistry, settings: Settings
) -> None:
    saved = skills.SkillCalibration.model_validate(state)
    available = registry.available_skills(settings)
    model = settings.decision_model
    current = skills.build_skill_selector(
        available, state, decision_model=model
    ).calibration(model)
    if saved.decision_model != model or not saved.thresholds:
        raise ValueError(
            "The calibration must contain thresholds for the pinned decision model"
        )
    stale = [
        name
        for name, value in saved.thresholds.items()
        if current.thresholds.get(name) != value
    ]
    if stale:
        raise ValueError(
            f"Calibration has outdated or unavailable skill criteria: {', '.join(stale)}"
        )


def evaluate(args, scratch: Path):
    legacy = incumbent_selector(args.incumbent, scratch)
    settings = Settings()
    state = json.loads(args.calibration.read_bytes()) if args.calibration else None
    candidate_selector = partial(skills.select_skills, state=state)
    model = settings.decision_model
    if not model.startswith("typesafe:jev-") or model.endswith(("latest", "preview")):
        raise ValueError("Set FLEET_DECISION_MODEL to an exact Jev version")
    catalog = skills.SkillRegistry.load(settings.skills_dir, fallback_to_bundled=True)
    lines = args.dataset.read_text().splitlines()
    labeled = [json.loads(line) for line in lines if line.strip()]
    project = all(row.get("project") for row in labeled)
    registry = catalog if project else catalog.with_installed([INSTALLED.read_bytes()])
    if state is not None:
        check_calibration(state, registry, settings)
    dataset = skill_examples(labeled, registry, settings)
    rows = [ex for ex in dataset if ex.split == "holdout"]
    if not rows:
        raise ValueError("No holdout examples")
    if args.dry_run:
        print(
            json.dumps(
                {
                    "pairs": len(rows) * args.repeats,
                    "skills": [s.name for s in registry.available_skills(settings)],
                    "model": model,
                }
            )
        )
        return True
    dspy.configure_cache(enable_disk_cache=False, enable_memory_cache=False)

    def paired(job):
        repeat, ex = job
        lm = dspy.LM(model, cache=False)
        old, old_error, old_time = apply_arm(legacy, settings, registry, ex, lm)
        new, new_error, new_time = apply_arm(
            candidate_selector, settings, registry, ex, lm, files=True
        )
        return {
            "id": ex.lineage,
            "repeat": repeat,
            "expected": ex.expected_skills,
            "forbidden": ex.forbidden_skills,
            "incumbent": old,
            "candidate": new,
            "incumbent_error": old_error,
            "candidate_error": new_error,
            "incumbent_seconds": old_time,
            "candidate_seconds": new_time,
        }

    args.output.mkdir(parents=True, exist_ok=True)
    paired_rows = []
    results_file = args.output / "paired.jsonl"
    cases = ((n, ex) for n in range(1, args.repeats + 1) for ex in rows)
    with ThreadPoolExecutor(max_workers=4) as pool, results_file.open("w") as stream:
        for record in pool.map(paired, cases):
            paired_rows.append(record)
            print(json.dumps(record), file=stream, flush=True)

    complete = [
        row
        for row in paired_rows
        if not (row["incumbent_error"] or row["candidate_error"])
    ]
    if not complete:
        raise RuntimeError("No complete paired routing results")
    incumbent, candidate = [
        metrics(complete, arm) for arm in ("incumbent", "candidate")
    ]
    exclusions = [
        row["id"]
        for row in complete
        if set(row["forbidden"]) & (set(row["candidate"]) - set(row["incumbent"]))
    ]
    recall_gain = candidate["recall"] - incumbent["recall"]
    extra_gain = candidate["extras"] - incumbent["extras"]
    summary = {
        "decision_model": model,
        "eligible_skills": [
            skill.name for skill in registry.available_skills(settings)
        ],
        "incumbent_ref": args.incumbent,
        "dspy_version": dspy.__version__,
        "dataset_sha256": hashlib.sha256(args.dataset.read_bytes()).hexdigest(),
        "calibration": str(args.calibration) if args.calibration else None,
        "calibration_sha256": (
            hashlib.sha256(args.calibration.read_bytes()).hexdigest()
            if args.calibration
            else None
        ),
        "completed_pairs": len(complete),
        "scheduled_pairs": len(paired_rows),
        "incumbent": incumbent,
        "candidate": candidate,
        "recall_gain": recall_gain,
        "extra_activation_gain": extra_gain,
        "new_exclusion_violations": exclusions,
        "qualified": (
            len(complete) == len(paired_rows)
            and (candidate["exact"] == 1 if project else recall_gain >= 0.10 - 1e-9)
            and extra_gain <= 0.05 + 1e-9
            and not exclusions
        ),
    }
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))
    return summary["qualified"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--incumbent", required=True, help="Git ref with the serving selector"
    )
    parser.add_argument("--repeats", type=int, default=3, choices=range(1, 6))
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--calibration", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    with TemporaryDirectory() as scratch:
        raise SystemExit(0 if evaluate(parser.parse_args(), Path(scratch)) else 1)
