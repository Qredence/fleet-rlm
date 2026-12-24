"""The native DSPy RLM that works in a session's workspace."""

from .adapter import WorkspaceAdapter
from .program import (
    INPUT_NAMES,
    WorkspaceTask,
    bind_program,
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
