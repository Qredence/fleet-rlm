"""Stand-ins for a Daytona sandbox."""

import asyncio
import base64
import hashlib
import json
import os
import stat
import sys
from datetime import UTC, datetime
from importlib.metadata import version as installed_version
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from daytona.v2 import BadRequestError, FileInfo, ListResult


class LocalWorker:
    def __init__(self, process, tag, sandbox):
        self.process = process
        self.id = tag
        self.sandbox = sandbox
        self.cursor = 0

    async def write_stdin(self, message):
        frame = json.loads(message)
        if frame["kind"] == "reply":
            self.sandbox.replies.append(frame)
        else:
            self.sandbox.run_code_timeouts.append(frame["rpc_timeout"])
        self.process.stdin.write(message.encode())
        await self.process.stdin.drain()

    async def stream_logs(self, *, cursor, encoding):
        assert encoding == "base64"
        while chunk := await self.process.stdout.read(1024):
            cut = len(chunk) // 2 or 1
            for part in (chunk[:cut], chunk[cut:]):
                if part:
                    self.cursor += 1
                    yield SimpleNamespace(
                        type="log",
                        cursor=str(self.cursor),
                        frame=SimpleNamespace(channel="stdout", data=base64.b64encode(part)),
                    )

    async def delete(self):
        self.sandbox.deleted.append(self)


class LocalSandbox:
    """Run the production worker locally through the v2 process interface."""

    def __init__(self, cwd):
        self.cwd = cwd
        self.process = self
        self.fs = self
        self.contexts = []
        self.deleted = []
        self.replies = []
        self.run_code_timeouts = []
        self.worker_timeouts = []
        self.state = "started"
        self.id = "test-sandbox"
        self.labels = {"fleet-runtime": "v2", "fleet-dspy": installed_version("dspy")}
        self.wait = AsyncMock()
        self.refresh_data = AsyncMock()

    async def list(self, path, /, *, depth=None):
        max_depth = 1 if depth is None else depth
        items = []

        def walk(directory, level):
            for entry in sorted(os.scandir(directory), key=lambda item: item.name):
                info = os.lstat(entry.path)
                is_dir = stat.S_ISDIR(info.st_mode)
                items.append(
                    FileInfo(
                        name=entry.name,
                        path=entry.path,
                        size=info.st_size,
                        is_dir=is_dir,
                        mode=stat.filemode(info.st_mode),
                        permissions=f"{stat.S_IMODE(info.st_mode):04o}",
                        owner="root",
                        group="root",
                        modified_at=datetime.fromtimestamp(info.st_mtime, tz=UTC),
                        mod_time=str(info.st_mtime_ns),
                    )
                )
                if len(items) > 10_000:
                    raise BadRequestError(
                        "listing exceeded 10000 entry limit", status_code=400, code="BAD_REQUEST"
                    )
                if is_dir and level < max_depth:
                    walk(entry.path, level + 1)

        walk(str(path), 1)
        return ListResult(items=items)

    async def write_bytes(self, path, data, *, atomic):
        assert atomic
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(data)

    async def write_many(self, files, *, atomic):
        for path, data in files.items():
            await self.write_bytes(path, data, atomic=atomic)
        return SimpleNamespace(errors=())

    async def upload_file(self, source, destination, *, atomic):
        await self.write_bytes(destination, Path(source).read_bytes(), atomic=atomic)

    async def download_file(self, source, destination, **_options):
        Path(destination).write_bytes(Path(source).read_bytes())

    async def remove(self, path):
        Path(path).unlink(missing_ok=True)

    async def start(self, *, argv, cwd, stdin, tag, execution_timeout=None):
        assert cwd == "/workspace" and stdin == "open"
        self.worker_timeouts.append(execution_timeout)
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            *argv[1:],
            cwd=self.cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        worker = LocalWorker(process, tag, self)
        self.contexts.append(worker)
        return worker

    async def kill_all(self, *, tag, timeout):
        for worker in self.contexts:
            if worker.id == tag and worker.process.returncode is None:
                worker.process.kill()
                await worker.process.wait()

    async def run(self, *, argv, timeout, execution_timeout):
        executable = [sys.executable, *argv[1:]] if argv[0] == "python" else list(argv)
        process = await asyncio.create_subprocess_exec(
            *executable,
            cwd=self.cwd,
            stdout=asyncio.subprocess.PIPE,
        )
        stdout, _ = await process.communicate()
        return SimpleNamespace(exit_code=process.returncode, stdout=stdout.decode())


class MemorySandbox:
    """Keep uploaded files in memory and answer the checks of their digests."""

    def __init__(self):
        self.files = {}
        self.removed = []

        async def run(*, argv, **_options):
            path, sha256, _size = argv[-3:]
            matches = hashlib.sha256(self.files.get(path, b"")).hexdigest() == sha256
            return SimpleNamespace(exit_code=0 if matches else 1)

        async def remove(path, *, recursive):
            assert recursive
            self.removed.append(path)

        async def upload(source, destination, *, atomic):
            assert atomic
            self.files[destination] = source.read_bytes()

        self.process = SimpleNamespace(run=run)
        self.fs = SimpleNamespace(upload_file=upload, remove=remove)
