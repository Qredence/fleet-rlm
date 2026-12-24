"""The native DSPy RLM that works in a session's workspace."""

from .adapter import WorkspaceAdapter
from .program import (
    WorkspaceTask,
    bind_program,
    build_program,
    child_output,
    invoke_workspace,
    require_answer,
    strip_dynamic_tool_docs,
)
from .telemetry import DelegationBudget, TurnTelemetry
