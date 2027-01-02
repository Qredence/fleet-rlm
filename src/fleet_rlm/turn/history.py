"""Read-only, project-scoped evidence from completed sibling runs."""

from collections import defaultdict
from collections.abc import Iterator
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fleet_rlm.config import scrub_secrets
from fleet_rlm.db.models import ProjectFile, Run, RunFile, Session


def steps(parts: list[dict]) -> Iterator[dict]:
    """Project only visible computation. Never expose raw activity or provider metadata."""
    for part in parts:
        kind = part.get("type")
        if kind == "text":
            yield {"type": "answer", "text": part["text"]}
        elif kind == "data-web-call":
            data = part["data"]
            yield {
                "type": "web",
                "id": part.get("id"),
                **{k: data[k] for k in ("tool", "target", "outcome", "result") if k in data},
            }
        elif kind in ("tool-python_exec", "tool-subagent"):
            item = {
                k: part[k]
                for k in ("type", "toolCallId", "input", "state", "errorText")
                if k in part
            }
            if "output" in part:
                output = part["output"]
                if kind == "tool-subagent":
                    if isinstance(output, dict):
                        item["steps"] = list(steps(output.get("parts", [])))
                else:
                    item["output"] = output
            yield item


def visible(project: UUID, current: UUID):
    return (
        Session.project_id == project,
        Session.id != current,
        Session.deleting.is_(False),
        Run.status == "completed",
        Run.answer.is_not(None),
    )


async def threads(
    db: AsyncSession, project: UUID, current: UUID, cursor: str, secrets: tuple[str, ...]
) -> dict:
    q = (
        select(Session.id, Session.title, func.count(Run.id), func.max(Run.finished_at))
        .join(Run)
        .where(*visible(project, current))
        .group_by(Session.id)
        .order_by(Session.id)
    )
    if cursor:
        q = q.where(Session.id > UUID(cursor))
    rows = (await db.execute(q.limit(21))).all()
    return {
        "items": [
            {
                "thread_id": str(i),
                "title": scrub_secrets(title, secrets),
                "turns": count,
                "last_completed": date.isoformat() if date else None,
            }
            for i, title, count, date in rows[:20]
        ],
        "next_cursor": str(rows[19][0]) if len(rows) > 20 else "",
    }


async def runs(
    db: AsyncSession,
    project: UUID,
    current: UUID,
    thread: UUID,
    cursor: str,
    secrets: tuple[str, ...],
) -> dict:
    q = select(Run).join(Session).where(*visible(project, current), Session.id == thread)
    if cursor:
        q = q.where(Run.id > UUID(cursor))
    records = list(await db.scalars(q.order_by(Run.id).limit(4)))
    if not records:
        raise ValueError("No visible completed turns at this cursor")
    refs_by_run: dict[UUID, list[RunFile]] = defaultdict(list)
    refs = await db.scalars(
        select(RunFile)
        .where(RunFile.run_id.in_([run.id for run in records]))
        .order_by(RunFile.path, RunFile.role)
    )
    for ref in refs:
        refs_by_run[ref.run_id].append(ref)
    items = []
    for run in records:
        inputs = run.project_inputs or []
        items.append(
            {
                "thread_id": str(thread),
                "run_id": str(run.id),
                "link": f"#/sessions/{thread}?run={run.id}",
                "user": run.prompt,
                "answer": run.answer,
                "steps": list(steps(run.ui_parts)),
                "project_inputs": [e for e in inputs if "id" in e],
                "opened_files": [e for e in inputs if "id" not in e],
                "files": [
                    {
                        "file_id": str(f.id),
                        "path": f.path,
                        "role": f.role,
                        "sha256": f.sha256,
                        "size_bytes": f.size_bytes,
                    }
                    for f in refs_by_run[run.id]
                ],
            }
        )
    more = await db.scalar(q.with_only_columns(Run.id).where(Run.id > records[-1].id).limit(1))
    return {
        "items": scrub_secrets(items, secrets),
        "next_cursor": str(records[-1].id) if more else "",
    }


async def original(
    db: AsyncSession, project: UUID, current: UUID, run_id: UUID, file_id: UUID
) -> RunFile | ProjectFile:
    run = await db.scalar(
        select(Run).join(Session).where(*visible(project, current), Run.id == run_id)
    )
    if run:
        file = await db.scalar(
            select(RunFile).where(RunFile.run_id == run_id, RunFile.id == file_id)
        )
        if file:
            return file
        if any(e.get("id") == str(file_id) for e in run.project_inputs or []):
            version = await db.scalar(
                select(ProjectFile).where(
                    ProjectFile.project_id == project, ProjectFile.id == file_id
                )
            )
            if version:
                return version
    raise ValueError("Original file unavailable")
