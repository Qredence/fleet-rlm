"""AI SDK stream frames, and the live run that viewers follow."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from fleet_rlm.rlm import tools
from fleet_rlm.turn.callbacks import Row, RunActivity
from fleet_rlm.turn.state import Turn


@dataclass
class LiveRun:
    turn: Turn
    snapshot: dict[tuple, dict] = field(default_factory=dict)
    readers: set[asyncio.Queue[dict]] = field(default_factory=set)
    ended: bool = False

    async def put(self, frame: dict) -> None:
        kind = frame["type"]
        # Preliminary output and child updates replace the preceding snapshot.
        if kind.startswith("tool-output-"):
            key = ("output", frame["toolCallId"])
        elif kind.startswith("data-") and "id" in frame:
            key = (kind, frame["id"])
        else:
            key = (len(self.snapshot),)
        self.snapshot[key] = frame
        for reader in tuple(self.readers):
            if frame.get("preliminary") and reader.qsize() >= 64:
                continue  # A slow viewer skips progress. A later frame supersedes it.
            try:
                reader.put_nowait(frame)
            except asyncio.QueueFull:
                self.readers.discard(reader)
                reader.shutdown(immediate=True)

    def close(self) -> None:
        self.ended = True
        for reader in self.readers:
            reader.shutdown()

    def follow(self) -> AsyncIterator[dict]:
        """Attach a viewer now: the current snapshot, then every later frame."""
        reader: asyncio.Queue[dict] = asyncio.Queue(maxsize=256)
        self.readers.add(reader)
        if self.ended:
            reader.shutdown()
        return self._stream(reader, tuple(self.snapshot.values()))

    async def _stream(
        self, reader: asyncio.Queue[dict], snapshot: tuple[dict, ...]
    ) -> AsyncIterator[dict]:
        try:
            for frame in snapshot:
                yield frame
            try:
                while True:
                    yield await reader.get()
            except asyncio.QueueShutDown:
                if reader not in self.readers:
                    raise ConnectionError(
                        "Viewer fell behind. Reattach to the current snapshot."
                    ) from None
        finally:
            self.readers.discard(reader)


class UiPartAccumulator:
    """Emit AI SDK v1 chunks and retain the matching JSON-serializable message parts."""

    def __init__(self, message_id: str):
        self.message_id = message_id
        self._parts: list[dict] = []
        self._tool_parts: dict[str, dict] = {}
        self.python_calls: dict[int, str] = {}
        self._next_id = 0

    def snapshot(self) -> list[dict]:
        return deepcopy(self._parts)

    def message(self) -> dict:
        return {"id": self.message_id, "role": "assistant", "parts": self.snapshot()}

    def new_id(self) -> str:
        self._next_id += 1
        return f"{self.message_id}:{self._next_id}"

    def start(self) -> dict:
        return {"type": "start", "messageId": self.message_id}

    def data(
        self,
        name: Literal[
            "skills", "file-tree", "web-call", "turn-details", "python-submission", "run-activity"
        ],
        value: dict,
        *,
        key: str | None = None,
    ) -> dict:
        part = {
            "type": f"data-{name}",
            "id": f"{self.message_id}:{key or name}",
            "data": deepcopy(value),
        }
        for index, existing in enumerate(self._parts):
            if existing.get("id") == part["id"]:
                self._parts[index] = part
                break
        else:
            self._parts.append(part)
        return deepcopy(part)

    def finish(self, answer: str) -> Iterator[dict]:
        part_id = self.new_id()
        self._parts.append({"type": "text", "text": answer, "state": "done"})
        yield {"type": "text-start", "id": part_id}
        yield {"type": "text-delta", "id": part_id, "delta": answer}
        yield {"type": "text-end", "id": part_id}
        yield {"type": "finish", "finishReason": "stop"}

    def _tool(self, call_id: str, name: str, state: str) -> dict:
        if call_id in self._tool_parts:
            raise ValueError(f"Duplicate UI tool call {call_id!r}")
        part = {"type": f"tool-{name}", "toolCallId": call_id, "state": state}
        self._tool_parts[call_id] = part
        self._parts.append(part)
        return part

    def python(self, call_id: str, code: str) -> Iterator[dict]:
        code = code.strip()
        if code.startswith("```") and code.endswith("```") and "\n" in code:
            code = code.split("\n", 1)[1][:-3].rstrip()
        part = self._tool(call_id, "python_exec", "input-streaming")
        part["inputEncoding"] = "text"
        yield {
            "type": "tool-input-start",
            "toolCallId": call_id,
            "toolName": "python_exec",
            "inputEncoding": "text",
        }
        part.update(input=code, rawInput=code)
        yield {"type": "tool-input-delta", "toolCallId": call_id, "inputTextDelta": code}

    def subagent(self, call_id: str, tool_input: dict) -> dict:
        part = self._tool(call_id, "subagent", "input-available")
        part["input"] = deepcopy(tool_input)
        return {
            "type": "tool-input-available",
            "toolCallId": call_id,
            "toolName": "subagent",
            "input": deepcopy(tool_input),
        }

    def tool_output(self, call_id: str, output: Any, *, preliminary: bool | None = None) -> dict:
        part = self._tool_parts[call_id]
        for key in ("inputEncoding", "rawInput", "errorText"):
            part.pop(key, None)
        part.update(state="output-available", output=deepcopy(output))
        frame = {"type": "tool-output-available", "toolCallId": call_id, "output": output}
        if preliminary is not None:
            part["preliminary"] = frame["preliminary"] = preliminary
        else:
            part.pop("preliminary", None)
        return deepcopy(frame)

    def tool_error(self, call_id: str, error: str) -> dict:
        part = self._tool_parts[call_id]
        for key in ("inputEncoding", "output", "preliminary"):
            part.pop(key, None)
        part.update(state="output-error", errorText=error)
        return {"type": "tool-output-error", "toolCallId": call_id, "errorText": error}


def error_frame(error: str) -> dict:
    return {"type": "error", "errorText": error}


@dataclass(frozen=True, slots=True)
class _ChildStream:
    parent_id: str
    call_id: str
    parts: UiPartAccumulator


class UiStream:
    """Build live nested snapshots in memory for one HTTP turn."""

    def __init__(self, root_id: str, emit: Callable[[dict], Awaitable[None]]):
        self._root = UiPartAccumulator(root_id)
        self._children: dict[str, _ChildStream] = {}
        self._emit = emit
        self._web_calls: dict[str, dict] = {}
        self._started = False

    def _parts(self, run_id: str) -> UiPartAccumulator:
        if run_id == self._root.message_id:
            return self._root
        return self._children[run_id].parts

    def snapshot(self, run_id: str) -> list[dict]:
        return self._parts(run_id).snapshot()

    async def _forward(self, run_id: str, frame: dict) -> None:
        while run_id != self._root.message_id:
            child = self._children[run_id]
            run_id = child.parent_id
            frame = self._parts(run_id).tool_output(
                child.call_id, child.parts.message(), preliminary=True
            )
        await self._emit(frame)

    async def skills(
        self, run_id: str, scores: list[tuple[str, float]], *, pins: tuple[str, ...] = ()
    ) -> None:
        skills = [
            {"name": name, "score": score, "source": "pinned" if name in pins else "automatic"}
            for name, score in scores
        ]
        await self._forward(run_id, self._parts(run_id).data("skills", {"skills": skills}))

    def file_tree(self, run_id: str, files: list[dict]) -> dict:
        return self._parts(run_id).data("file-tree", {"files": files})

    async def files(self, run_id: str, files: list[dict]) -> None:
        await self._forward(run_id, self.file_tree(run_id, files))

    async def web_call(self, event: tools.WebCallEvent) -> None:
        row = asdict(event)
        if row.get("result") is None:
            row.pop("result", None)
        if event.outcome == "running":
            self._web_calls[event.id] = row
        else:
            self._web_calls.pop(event.id, None)
        await self._emit(self._root.data("web-call", row, key=event.id))

    def interrupt_web_calls(self) -> list[dict]:
        frames = [
            self._root.data("web-call", {**call, "outcome": "interrupted"}, key=call_id)
            for call_id, call in self._web_calls.items()
        ]
        self._web_calls.clear()
        return frames

    def turn_details(self, details: dict) -> dict:
        return self._root.data("turn-details", details)

    def finish(self, answer: str) -> list[dict]:
        return list(self._root.finish(answer))

    def start(self) -> dict:
        self._started = True
        return self._root.start()

    def activity(self, row: dict) -> dict:
        return self._root.data("run-activity", row, key=f"activity:{row['id']}")

    async def publish_activity(self, row: dict) -> None:
        await self._emit(self.activity(row))

    @staticmethod
    def _python_frames(parts: UiPartAccumulator, event: tools.RunEvent) -> Iterator[dict]:
        match event:
            case tools.PythonExecStartedEvent(execution_id, code):
                call_id = parts.new_id()
                parts.python_calls[execution_id] = call_id
                yield from parts.python(call_id, code)
            case tools.PythonExecProgressEvent(execution_id, stdout):
                yield parts.tool_output(parts.python_calls[execution_id], stdout, preliminary=True)
            case tools.PythonExecCompletedEvent(execution_id, output, submission):
                call_id = parts.python_calls.pop(execution_id)
                # Record the terminal result before publishing the submission marker.
                frame = parts.tool_output(call_id, output)
                if submission:
                    yield parts.data("python-submission", {"tool_call_id": call_id}, key=call_id)
                yield frame
            case tools.PythonExecFailedEvent(execution_id, error):
                yield parts.tool_error(parts.python_calls.pop(execution_id), error)

    def _frames(self, parts: UiPartAccumulator, event: tools.RunEvent) -> Iterator[dict]:
        match event:
            case tools.RunStartedEvent():
                yield parts.start()
            case tools.SubagentStartedEvent(child):
                call_id = parts.new_id()
                self._children[child.id] = _ChildStream(
                    child.parent_id, call_id, UiPartAccumulator(child.id)
                )
                yield parts.subagent(call_id, {"task": child.prompt, "kind": child.kind})
            case tools.SubagentCompletedEvent(child_id):
                child = self._children.pop(child_id)
                yield parts.tool_output(child.call_id, child.parts.message(), preliminary=False)
            case tools.SubagentFailedEvent(child_id, error):
                yield parts.tool_error(self._children.pop(child_id).call_id, error)
            case tools.RunResultEvent(answer):
                yield from parts.finish(answer)
            case _:
                yield from self._python_frames(parts, event)

    async def publish(self, run_id: str, event: tools.RunEvent) -> None:
        if isinstance(event, tools.WebCallEvent):
            await self.web_call(event)
            return
        if isinstance(event, tools.RunStartedEvent) and run_id == self._root.message_id:
            if not self._started:
                await self._emit(self.start())
            return
        for frame in self._frames(self._parts(run_id), event):
            await self._forward(run_id, frame)


class ActivityStream:
    """Send live rows and collect unsent updates for the terminal transcript."""

    def __init__(self, activity: RunActivity, stream: UiStream):
        self.activity = activity
        self._stream = stream
        self._sent: dict[str, Row] = {}
        self._writer = asyncio.create_task(self._deliver())

    async def _deliver(self) -> None:
        while True:
            await self.activity.ready.wait()
            for row in self.activity.take():
                await self._stream.publish_activity(dict(row))
                self._sent[row["id"]] = row

    async def stop(self) -> None:
        self._writer.cancel()
        await asyncio.gather(self._writer, return_exceptions=True)

    def close(self, *, timed_out: bool = False, failed: bool = False) -> list[dict]:
        if failed and all(row["kind"] != "memory" for row in self.activity.rows()):
            self.activity.finish(self.activity.start("memory"), "skipped")
        return [
            self._stream.activity(dict(row))
            for row in self.activity.close(timed_out=timed_out)
            if self._sent.get(row["id"]) != row
        ]

    def rejected_publication(self, parts: list[dict]) -> list[dict]:
        for index, part in enumerate(parts):
            if part["type"] == "data-run-activity" and part["data"]["kind"] == "publish":
                row = {**part["data"], "status": "failed", "error": "operation_failed"}
                row.pop("artifacts", None)
                row.pop("evidence", None)
                parts[index] = self._stream.activity(row)
                return [parts[index]]
        return []
