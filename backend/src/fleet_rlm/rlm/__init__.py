"""The native DSPy RLM that works in a session's workspace."""

from .adapter import WorkspaceAdapter
from .program import (
    WorkspaceTask,
    build_program,
    require_answer,
    scoped_program,
    strip_dynamic_tool_docs,
)
from .telemetry import TurnTelemetry
