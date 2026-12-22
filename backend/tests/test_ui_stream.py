"""The AI SDK frames that a turn's events become."""

import json

from fleet_rlm import tools as tool_api
from fleet_rlm import ui_stream


async def test_ui_stream_marks_only_terminal_python_output_as_submission():
    frames = []
    snapshots_at_marker = []

    async def emit(frame):
        frames.append(frame)
        if frame["type"] == "data-python-submission":
            snapshots_at_marker.append(stream.snapshot("root"))

    stream = ui_stream.UiStream("root", emit)
    payload = {"answer": "5", "artifact_paths": []}
    for execution_id, submission in enumerate((False, True)):
        await stream.publish("root", tool_api.PythonExecStartedEvent(execution_id, "run()"))
        if submission:
            await stream.publish(
                "root", tool_api.PythonExecProgressEvent(execution_id, "working\n")
            )
        await stream.publish(
            "root", tool_api.PythonExecCompletedEvent(execution_id, payload, submission=submission)
        )

    ordinary, preview, marker, submitted = [
        frame
        for frame in frames
        if frame["type"] in {"tool-output-available", "data-python-submission"}
    ]
    assert ordinary["output"] == submitted["output"] == payload
    assert preview["preliminary"] is True and preview["output"] == "working\n"
    assert preview["toolCallId"] == submitted["toolCallId"]
    assert marker["data"] == {"tool_call_id": submitted["toolCallId"]}
    assert ordinary["toolCallId"] != submitted["toolCallId"]
    assert snapshots_at_marker == [stream.snapshot("root")]
    _, final_part, persisted_marker = snapshots_at_marker[0]
    assert persisted_marker == marker
    assert final_part["output"] == payload and "preliminary" not in final_part


def test_ui_frames_and_lossless_nested_snapshots():
    root = ui_stream.UiPartAccumulator("root")
    assert root.start() == {"type": "start", "messageId": "root"}
    assert root.data("skills", {"skills": [{"name": "csv", "score": 0.8}]})["type"] == "data-skills"
    reason = list(root.reasoning("Check the input"))
    assert [frame["type"] for frame in reason] == [
        "reasoning-start",
        "reasoning-delta",
        "reasoning-end",
    ]
    assert len({frame["id"] for frame in reason}) == 1
    code = "print('x')"
    assert list(root.python("py", code)) == [
        {
            "type": "tool-input-start",
            "toolCallId": "py",
            "toolName": "python_exec",
            "inputEncoding": "text",
        },
        {"type": "tool-input-delta", "toolCallId": "py", "inputTextDelta": code},
    ]
    assert root.tool_error("py", "invalid")["type"] == "tool-output-error"
    assert (
        root.subagent("a", {"task": "Count", "kind": "subagent"})["type"] == "tool-input-available"
    )
    child = ui_stream.UiPartAccumulator("child")
    child.subagent("b", {"task": "Verify", "kind": "llm_query"})
    grandchild = ui_stream.UiPartAccumulator("grandchild")
    early = root.tool_output("a", child.message(), preliminary=True)
    list(grandchild.finish("Verified"))
    child.tool_output("b", grandchild.message(), preliminary=False)
    partial = root.tool_output("a", child.message(), preliminary=True)
    list(child.finish("Two"))
    final = root.tool_output("a", child.message(), preliminary=False)
    root.data("file-tree", {"files": []})
    root.data("file-tree", {"files": [{"path": "counts.csv"}]})
    finish = list(root.finish("Two rows"))
    assert [frame["type"] for frame in finish] == ["text-start", "text-delta", "text-end", "finish"]
    assert early["output"]["parts"][0]["state"] == "input-available"
    assert partial["preliminary"] and len(partial["output"]["parts"]) == 1
    assert final["preliminary"] is False
    expected = [
        {
            "type": "data-skills",
            "id": "root:skills",
            "data": {"skills": [{"name": "csv", "score": 0.8}]},
        },
        {"type": "reasoning", "id": reason[0]["id"], "text": "Check the input", "state": "done"},
        {
            "type": "tool-python_exec",
            "toolCallId": "py",
            "state": "output-error",
            "input": code,
            "rawInput": code,
            "errorText": "invalid",
        },
        {
            "type": "tool-subagent",
            "toolCallId": "a",
            "state": "output-available",
            "input": {"task": "Count", "kind": "subagent"},
            "output": child.message(),
            "preliminary": False,
        },
        {
            "type": "data-file-tree",
            "id": "root:file-tree",
            "data": {"files": [{"path": "counts.csv"}]},
        },
        {"type": "text", "text": "Two rows", "state": "done"},
    ]
    snapshot = root.snapshot()
    assert json.loads(json.dumps(snapshot)) == expected
    snapshot[3]["output"]["parts"][0]["output"]["parts"].clear()
    assert root.snapshot() == expected
