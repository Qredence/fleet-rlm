"""Dataset loaders for RLM, skill and memory optimization."""

from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

import dspy
from sqlalchemy import select

from .. import datasets, db, rlm, skills
from .. import memory as memories_api
from ..config import Settings
from ..datasets import MemoryRow, RlmRow, SkillRow, checked, parse_verifier, read_jsonl
from .common import DatabaseSafetyError


def load_rlm_dataset(
    path: Path,
    *,
    settings: Settings | None = None,
    registry: skills.SkillRegistry | None = None,
) -> list[dspy.Example]:
    """Load labeled RLM evaluation examples from a JSONL file."""
    fixtures_module_path, fixtures_fallback_dirs = datasets.fixture_search_paths(
        path, settings=settings
    )
    by_name = registry.pin_names() if registry is not None else None
    examples: list[dspy.Example] = []
    for index, raw in read_jsonl(path):
        location = f"{path}:{index}"
        row = checked(RlmRow.model_validate, raw, location=location)
        checked(parse_verifier, row.verifier, location=f"{location}: verifier")

        if isinstance(row.active_skills, str) and row.active_skills.strip():
            active_skills: str = row.active_skills
        elif row.skill_names:
            if by_name is None:
                catalog = (
                    skills.SkillRegistry.discover(settings)
                    if settings
                    else skills.SkillRegistry.load(Path("skills"), fallback_to_bundled=True)
                )
                by_name = catalog.pin_names()
            unknown = [name for name in row.skill_names if name not in by_name]
            if unknown:
                raise ValueError(f"{location}: unknown skill_names {unknown!r}")
            active_skills = skills.render_active_skills([by_name[name] for name in row.skill_names])
        else:
            active_skills = str(row.active_skills or "")

        web = row.enable_web_tools
        if web is None:
            web = "web-research" in row.skill_names or row.web_fixtures is not None

        examples.append(
            dspy.Example(
                task=row.task,
                files_manifest=list(row.files_manifest or []),
                memories=list(row.memories or []),
                active_skills=active_skills,
                prior_turns=[turn.model_dump(exclude_none=True) for turn in row.prior_turns],
                project_instructions=row.project_instructions,
                answer=row.answer or "",
                benchmark=row.benchmark,
                family=row.family,
                artifact_paths=list(row.artifact_paths or []),
                case_id=row.id or f"row-{len(examples) + 1}",
                lineage=row.lineage,
                split=row.split,
                skill_names=row.skill_names,
                fixture_id=row.fixture_id,
                fixtures_module_path=str(fixtures_module_path) if fixtures_module_path else None,
                fixtures_fallback_dirs=[str(p) for p in fixtures_fallback_dirs],
                input_files=row.input_files,
                web_fixtures=row.web_fixtures,
                verifier=row.verifier,
                blocking=row.blocking,
                max_expected_actions=row.max_expected_actions,
                enable_web_tools=web,
                enable_spawn_agent=row.enable_spawn_agent is not False,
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
    return skill_examples(read_jsonl(path), registry, settings, source=str(path))


def skill_examples(
    rows: Iterable[tuple[int, dict[str, Any]]],
    registry: skills.SkillRegistry,
    settings: Settings | None,
    *,
    source: str = "Row",
) -> list[dspy.Example]:
    """Read labeled skill-selector rows, preserving runtime multi-turn formatting."""
    skill_names = registry.label_names(settings)
    examples: list[dspy.Example] = []
    for index, raw in rows:
        location = f"{source}:{index}"
        row = checked(SkillRow.model_validate, raw, location=location)
        labels = row.labels(skill_names, location=location)
        prior_turns = [turn.model_dump(exclude_none=True) for turn in row.prior_turns]
        files = [file.model_dump() for file in row.workspace_files]
        primary = [labels.primary] if labels.primary else []
        expected = list(dict.fromkeys([*labels.pinned, *primary, *labels.secondary]))
        examples.append(
            dspy.Example(
                task=skills.format_selector_task(
                    row.task,
                    prior_turns,
                    files=files,
                    project=row.project,
                    pins=labels.pinned,
                    settings=settings,
                ),
                raw_task=row.task,
                prior_turns=prior_turns,
                workspace_files=files,
                project=row.project,
                is_multi_turn=bool(prior_turns),
                needs_skill=bool(expected),
                expected_skill=labels.primary,
                secondary_skills=labels.secondary,
                expected_skills=expected,
                pinned_skills=labels.pinned,
                forbidden_skills=labels.forbidden,
                lineage=row.lineage,
                split=row.split,
            ).with_inputs("task")
        )
    return examples


def load_memory_dataset(path: Path) -> list[dspy.Example]:
    return memory_examples(read_jsonl(path), source=str(path))


def memory_examples(
    rows: Iterable[tuple[int, dict[str, Any]]], *, source: str = "Row"
) -> list[dspy.Example]:
    examples = []
    for index, raw in rows:
        row = checked(MemoryRow.model_validate, raw, location=f"{source}:{index}")
        memories = [
            {
                "id": memory.id or f"mem-{number}",
                "content": memories_api.memory_fact(memory.content)[:1000],
                "scope": memory.scope or "session",
                "status": memory.status or ("approved" if memory.approved else "pending"),
            }
            for number, memory in enumerate(row.existing_memories[:3], 1)
        ]
        examples.append(
            dspy.Example(
                task=row.task[:2000],
                answer=row.answer.strip()[:4000],
                worth_saving=row.worth_saving,
                action=row.action or ("insert" if row.worth_saving else "skip"),
                scope=row.scope or "session",
                existing_memories=memories,
                lineage=row.lineage,
                split=row.split,
            ).with_inputs("task", "answer", "existing_memories")
        )
    return examples
