"""Choose the Skills for a chat turn and record why."""

import asyncio
import logging
from collections.abc import Sequence
from typing import Any

from mlflow.entities import LiveSpan

from fleet_rlm import db as store
from fleet_rlm.config import Settings
from fleet_rlm.llm.access import open_decision_lm
from fleet_rlm.runtime import Runtime
from fleet_rlm.skills.registry import pinned_skills_for_request
from fleet_rlm.skills.router import (
    SkillSelection,
    build_selection,
    select_skills_async,
    unavailable_skill_selection,
)
from fleet_rlm.tracing import record
from fleet_rlm.turn.callbacks import RunActivity
from fleet_rlm.turn.state import Turn

_LOG = logging.getLogger(__name__)


_SKILL_ROUTING_SECONDS = 12


def record_skill_route(
    activity: RunActivity, row_id: str | None, routing: LiveSpan | None, selection: SkillSelection
) -> None:
    selected = [skill.name for skill in selection.active_skills]
    activity.evidence(
        row_id,
        outputs={
            "Decision model": selection.decision_model,
            "Model-selected skills": {
                name: selection.scores[name] for name in selected if name not in selection.pins
            },
            "Selected skill revisions": {
                skill.name: skill.revision
                for skill in selection.active_skills
                if skill.revision is not None
            },
        },
    )
    if routing is None:
        return
    mode = "automatic"
    if selection.pins:
        mode = "mixed" if len(selection.pins) < len(selected) else "pinned"
    outcome = "selected" if selected else "none"
    if not selection.automatic_available:
        outcome = "unavailable"
    record(
        routing.set_attributes,
        {
            "fleet.skills.selected": selected,
            "fleet.skills.pinned": list(selection.pins),
            "fleet.skills.route": mode,
            "fleet.skills.outcome": outcome,
            "fleet.skills.decision_model": selection.decision_model or "",
        },
    )


async def route_turn_skills(
    runtime: Runtime,
    effective: Settings,
    turn: Turn,
    prior_turns: list[dict[str, str]],
    files: list[store.File],
    selected_inputs: Sequence[dict] = (),
    state: dict[str, Any] | None = None,
) -> SkillSelection:
    registry = turn.skills
    pinned = pinned_skills_for_request(registry, turn.pinned_skills)
    if all(skill in pinned for skill in registry.available_skills(effective)):
        return build_selection(pinned, pins=pinned)
    loop = asyncio.get_running_loop()
    remaining = turn.deadline - loop.time()
    if remaining <= 0:
        raise TimeoutError("Turn timed out before skill routing")
    seconds = min(_SKILL_ROUTING_SECONDS, remaining / 2)
    model_name = effective.decision_model
    try:
        async with (
            asyncio.timeout(seconds),
            open_decision_lm(runtime, effective) as lm,
        ):
            model_name = lm.model
            selection = await select_skills_async(
                effective,
                registry,
                turn.prompt,
                turn.pinned_skills,
                prior_turns=prior_turns,
                project=True,
                files=[{"path": file.path, "kind": file.kind} for file in files]
                + [{"path": entry["project_path"], "kind": "input"} for entry in selected_inputs],
                decision_lm=lm,
                state=state,
            )
    except Exception as error:
        if loop.time() >= turn.deadline:
            if isinstance(error, TimeoutError):
                raise
            raise TimeoutError("Turn timed out during skill routing") from error
        if (task := asyncio.current_task()) is not None and task.cancelling() > 0:
            raise asyncio.CancelledError from error
        _LOG.info("Automatic skill selection unavailable (%s)", type(error).__name__)
        return unavailable_skill_selection(registry, turn.pinned_skills, model_name)
    if loop.time() >= turn.deadline:
        raise TimeoutError("Turn timed out during skill routing")
    return selection
