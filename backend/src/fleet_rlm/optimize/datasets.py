"""Dataset loaders for RLM, skill and memory optimization."""

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import dspy
from sqlalchemy import select

from .. import (
    db,
    opt_datasets,
    rlm,
    skills,
)
from .. import memory as memories_api
from ..config import Settings
from ..opt_datasets import (
    parse_lineage,
    parse_memory_row,
    parse_prior_turns,
    parse_project_instructions,
    parse_rlm_answer,
    parse_rlm_fixtures,
    parse_skill_labels,
    parse_skill_workspace,
    parse_split,
    read_jsonl,
)
from .common import DatabaseSafetyError


def _optional_text(value) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def load_rlm_dataset(
    path: Path,
    *,
    settings: Settings | None = None,
    registry: skills.SkillRegistry | None = None,
) -> list[dspy.Example]:
    """Load labeled RLM evaluation examples from a JSONL file."""
    fixtures_module_path, fixtures_fallback_dirs = opt_datasets.fixture_search_paths(
        path, settings=settings
    )
    by_name = registry.pin_names() if registry is not None else None
    examples: list[dspy.Example] = []
    for index, row in read_jsonl(path):
        location = f"{path}:{index}"
        task, answer, verifier = parse_rlm_answer(row, location=location)
        case_id = _optional_text(row.get("id")) or f"row-{len(examples) + 1}"
        lineage = parse_lineage(row.get("lineage"), location=location)
        split = parse_split(row.get("split"), location=location)
        prior_turns = parse_prior_turns(row.get("prior_turns"), location=location)
        project_instructions = parse_project_instructions(
            row.get("project_instructions"), location=location
        )

        raw_skill_names = row.get("skill_names") or []
        if not isinstance(raw_skill_names, list):
            raise ValueError(f"{path}:{index}: 'skill_names' must be a list of strings")
        skill_names = [
            str(name).removeprefix("@").strip() for name in raw_skill_names if str(name).strip()
        ]

        raw_active_skills = row.get("active_skills")
        if isinstance(raw_active_skills, str) and raw_active_skills.strip():
            active_skills: str = raw_active_skills
        elif skill_names:
            if by_name is None:
                catalog = (
                    skills.SkillRegistry.discover(settings)
                    if settings
                    else skills.SkillRegistry.load(Path("skills"), fallback_to_bundled=True)
                )
                by_name = catalog.pin_names()
            unknown = [name for name in skill_names if name not in by_name]
            if unknown:
                raise ValueError(f"{path}:{index}: unknown skill_names {unknown!r}")
            active_skills = skills.render_active_skills([by_name[name] for name in skill_names])
        else:
            active_skills = str(raw_active_skills or "")

        input_files, web_fixtures, max_expected_actions = parse_rlm_fixtures(row, location=location)

        web = row.get("enable_web_tools")
        if web is None:
            web = "web-research" in skill_names or web_fixtures is not None
        spawn = row.get("enable_spawn_agent")

        examples.append(
            dspy.Example(
                task=task,
                files_manifest=list(row.get("files_manifest") or []),
                memories=list(row.get("memories") or []),
                active_skills=active_skills,
                prior_turns=prior_turns,
                project_instructions=project_instructions,
                answer=answer,
                benchmark=row.get("benchmark"),
                family=row.get("family"),
                artifact_paths=list(row.get("artifact_paths") or []),
                case_id=case_id,
                lineage=lineage,
                split=split,
                skill_names=skill_names,
                fixture_id=_optional_text(row.get("fixture_id")),
                fixtures_module_path=str(fixtures_module_path) if fixtures_module_path else None,
                fixtures_fallback_dirs=[str(p) for p in fixtures_fallback_dirs],
                input_files=input_files,
                web_fixtures=web_fixtures,
                verifier=verifier,
                blocking=bool(row.get("blocking")),
                max_expected_actions=max_expected_actions,
                enable_web_tools=bool(web),
                enable_spawn_agent=spawn is None or bool(spawn),
            ).with_inputs(*rlm.INPUT_NAMES)
        )
    return examples


HISTORICAL_SKIP_REASONS = {
    "workspace_files": "the turn had workspace files whose original bytes are not recorded",
    "missing_file_provenance": "the run has no recorded workspace file tree",
    "malformed_file_provenance": "the run's recorded workspace file tree is malformed",
    "project_context": "the turn used project context or has incomplete discovery activity",
    "project_files": "the turn read project files whose bytes replay does not restore",
}


def _historical_skip_reason(ui_parts: Sequence[dict[str, Any]] | None) -> str | None:
    """Return why a historical run cannot be replayed exactly, or None for text-only runs.

    Replay never restores file bytes, and the persisted tree is the turn's final tree, so
    any listed file makes the original inputs unknowable. Only a recorded, well-formed,
    empty tree proves the turn was text-only; missing provenance is not that proof.
    """
    trees = [
        part.get("data")
        for part in ui_parts or ()
        if isinstance(part, dict) and part.get("type") == "data-file-tree"
    ]
    if not trees:
        return "missing_file_provenance"
    for data in trees:
        if not isinstance(data, dict) or not isinstance(data.get("files"), list):
            return "malformed_file_provenance"
        if data["files"]:
            return "workspace_files"
    return None


def _uses_project_context(part: object) -> bool:
    if not isinstance(part, dict) or part.get("type") not in {"data-run-activity", "data-skills"}:
        return False
    row = part.get("data")
    # Replay cannot restore selected Skill bodies from their digests.
    if not isinstance(row, dict) or row.get("skills"):
        return True
    kind = row.get("kind")
    if kind == "project_catalog":
        # Renaming an empty project can advance its revision without adding files.
        return not (
            row.get("preview") is True
            and row.get("status") == "completed"
            and row.get("count") == 0
        )
    if kind == "memory":
        return bool(row.get("memories") or row.get("procedures"))
    return kind in {"project_search", "project_excerpt", "project_file", "omitted"}


async def load_rlm_examples_from_db(
    database_url: str | None,
    settings: Settings,
    *,
    limit: int = 200,
) -> tuple[list[dspy.Example], dict[str, int]]:
    """Load replayable completed root runs from an isolated Neon branch database.

    Returns the examples and the number of runs skipped per reason. Runs whose original
    workspace inputs cannot be replayed exactly are skipped before any model call.
    """
    if limit <= 0:
        raise ValueError("limit must be positive")
    if not database_url:
        raise DatabaseSafetyError("Historical runs require an isolated database URL")
    branch_settings = settings.model_copy(
        update={"database_url": database_url, "database_direct_url": database_url}
    )
    engine, sessionmaker = db.create_db(branch_settings)
    try:
        async with sessionmaker() as session:
            runs = (
                await session.scalars(
                    select(db.Run)
                    .where(
                        db.Run.parent_run_id.is_(None),
                        db.Run.status == "completed",
                        db.Run.answer.is_not(None),
                    )
                    .order_by(db.Run.id.desc())
                    .limit(limit)
                )
            ).all()
    finally:
        await engine.dispose()

    examples: list[dspy.Example] = []
    skipped: dict[str, int] = {}
    for index, run in enumerate(runs, 1):
        if not run.prompt or run.answer is None:
            continue
        reason = "project_files" if run.project_inputs else _historical_skip_reason(run.ui_parts)
        if not reason and run.project_policy is not None:
            if any(_uses_project_context(part) for part in run.ui_parts or ()):
                reason = "project_context"
        if reason:
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        examples.append(
            dspy.Example(
                task=run.prompt,
                files_manifest=[],
                memories=[],
                active_skills="",
                prior_turns=[],
                # Replay the project guidance this turn was admitted with.
                project_instructions=(run.project_policy or {}).get("instructions", ""),
                answer=run.answer,
                artifact_paths=[],
                case_id=f"db-run-{getattr(run, 'id', index)}",
                lineage=None,
                split=None,
                verifier=None,
                blocking=False,
                max_expected_actions=None,
                enable_web_tools=False,
                enable_spawn_agent=True,
            ).with_inputs(*rlm.INPUT_NAMES)
        )
    return examples, dict(sorted(skipped.items()))


def load_skills_dataset(
    path: Path,
    registry: skills.SkillRegistry,
    *,
    settings: Settings | None = None,
) -> list[dspy.Example]:
    """Load labeled skill-selector rows from JSONL, preserving runtime multi-turn formatting."""
    skill_names = registry.label_names(settings)
    examples: list[dspy.Example] = []
    for index, row in read_jsonl(path):
        task = row.get("task")
        if not isinstance(task, str) or not task.strip():
            raise ValueError(f"{path}:{index}: Skill rows require a nonempty 'task'")
        location = f"{path}:{index}"
        prior_turns = parse_prior_turns(row.get("prior_turns"), location=location)
        project = opt_datasets.parse_skill_project(row, location=location)
        files = parse_skill_workspace(row.get("workspace_files"), location=location)
        primary, secondaries, pins, forbidden = parse_skill_labels(
            row,
            task=task,
            location=location,
            skill_names=skill_names,
        )
        expected = list(dict.fromkeys([*pins, *([primary] if primary else []), *secondaries]))
        examples.append(
            dspy.Example(
                task=skills.format_selector_task(
                    task.strip(),
                    prior_turns,
                    files=files,
                    project=project,
                    pins=pins,
                    settings=settings,
                ),
                raw_task=task.strip(),
                prior_turns=prior_turns,
                workspace_files=files,
                project=project,
                is_multi_turn=bool(prior_turns),
                needs_skill=bool(expected),
                expected_skill=primary,
                secondary_skills=secondaries,
                expected_skills=expected,
                pinned_skills=pins,
                forbidden_skills=forbidden,
                lineage=parse_lineage(row.get("lineage"), location=location),
                split=parse_split(row.get("split"), location=location),
            ).with_inputs("task")
        )
    return examples


def load_memory_dataset(path: Path) -> list[dspy.Example]:
    examples = []
    for index, row in read_jsonl(path):
        fields = parse_memory_row(row, index)
        memories = [
            {
                "id": str(memory.get("id") or f"mem-{number}"),
                "content": memories_api.memory_fact(str(memory.get("content") or ""))[:1000],
                "scope": str(memory.get("scope") or "session").strip(),
                "status": str(
                    memory.get("status")
                    or ("approved" if memory.get("approved", True) else "pending")
                ).strip(),
            }
            for number, memory in enumerate((row.get("existing_memories") or [])[:3], 1)
        ]
        examples.append(
            dspy.Example(
                **fields,
                existing_memories=memories,
                lineage=parse_lineage(row.get("lineage"), location=f"{path}:{index}"),
                split=parse_split(row.get("split"), location=f"{path}:{index}"),
            ).with_inputs("task", "answer", "existing_memories")
        )
    return examples
