"""The native DSPy RLM that works in a session's workspace."""

from .adapter import WorkspaceAdapter
from .history import bound_history, working_events
from .program import (
    INPUT_NAMES,
    WorkspaceTask,
    build_program,
    canonical_rlm_state,
    child_output,
    invoke_workspace,
    read_rlm_state,
    require_answer,
    save_program,
    scope_tools,
    strip_dynamic_tool_docs,
)
from .telemetry import DelegationBudget, TurnTelemetry
