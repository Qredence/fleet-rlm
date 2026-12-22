"""Choose the Skills for a chat turn and record why."""

import asyncio
import logging
from collections.abc import Sequence
from time import monotonic

import dspy
from mlflow.entities import LiveSpan

from ... import db as store
from ...activity import RunActivity
from ...config import Settings
from ...runtime import Runtime
from ...skills import (
    SkillSelection,
    pinned_skills_for_request,
    select_skills,
    unavailable_skill_selection,
)
from ...tracing import record
from ..models import _request_decision_lm
from .state import Turn

_LOG = logging.getLogger(__name__)


_SKILL_ROUTING_SECONDS = 12


def record_skill_route(
    activity: RunActivity, row_id: str | None, routing: LiveSpan | None, selection: SkillSelection
) -> None:
    selected = [skill.name for skill in selection.active_skills]
    activity.evidence(
        row_id,
        inputs={"Pinned skills": list(selection.pins)},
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
    promoted_decision_lm: dspy.BaseLM | None,
    selected_inputs: Sequence[dict] = (),
) -> SkillSelection:
    registry = turn.skills
    pinned = pinned_skills_for_request(registry, turn.pinned_skills)
    if all(skill in pinned for skill in registry.available_skills(effective)):
        return select_skills(effective, registry, turn.prompt, turn.pinned_skills)
    remaining = turn.deadline - asyncio.get_running_loop().time()
    seconds = min(_SKILL_ROUTING_SECONDS, remaining / 2)
    deadline = monotonic() + seconds
    lm = promoted_decision_lm
    try:
        async with asyncio.timeout(seconds):
            lm = lm or await _request_decision_lm(runtime, effective)
            return await asyncio.to_thread(
                select_skills,
                effective,
                registry,
                turn.prompt,
                turn.pinned_skills,
                prior_turns=prior_turns,
                project=turn.project_id is not None,
                files=[{"path": file.path, "kind": file.kind} for file in files]
                + [{"path": entry["project_path"], "kind": "input"} for entry in selected_inputs],
                decision_lm=lm,
                deadline=deadline,
            )
    except Exception as error:
        _LOG.info("Automatic skill selection unavailable (%s)", type(error).__name__)
        return unavailable_skill_selection(
            registry, turn.pinned_skills, getattr(lm, "model", effective.decision_model)
        )
