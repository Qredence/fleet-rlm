"""One live run owns its state. Subscribers never block the worker."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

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
