"""Run the host's cells one at a time in one namespace.

Requests arrive on stdin as JSON lines. A record for the host starts with a control character and
the cell's token. Any other output is the cell's own.
"""

import contextlib
import io
import json
import queue
import sys
import threading
import traceback
import types
import uuid

# Cells may import the files beside them. This comes after the imports above, so that a json.py in
# the workspace can't replace the worker's own modules.
sys.path.insert(0, "")
stdin, stdout, stderr = sys.stdin, sys.stdout, sys.stderr
sys.stdin = io.StringIO("")
cells = queue.Queue()
pending = {}
pending_lock = threading.Lock()
output_lock = threading.Lock()
workspace = types.ModuleType("__main__")
sys.modules["__main__"] = workspace
namespace: dict = workspace.__dict__
installed_tools: dict = {}
running = None


def read_requests():
    for line in stdin:
        request = json.loads(line)
        if request["kind"] == "execute":
            cells.put(request)
        else:
            with pending_lock:
                reply = pending.get((request["token"], request["id"]))
                if reply is not None:
                    reply.put_nowait(request)
    cells.put(None)


class Submitted(BaseException):
    """Ends the cell. Its argument holds the submitted values."""


class BoundedWriter:
    def __init__(self, stream, limit):
        self.stream = stream
        self.remaining = limit

    def write(self, text):
        with output_lock:
            if self.remaining > 0:
                self.stream.write(text[: self.remaining])
                self.remaining -= len(text)
        return len(text)

    def flush(self):
        self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


class Cell:
    """What one execution exchanges with the host."""

    def __init__(self, request):
        self.token = request["token"]
        self.fields = request["fields"]
        self.frame_limit = request["frame_limit"]
        self.rpc_timeout = request["rpc_timeout"]

    def emit(self, data):
        payload = json.dumps(data, allow_nan=False, separators=(",", ":"))
        if len(payload) > self.frame_limit:
            raise ValueError("Interpreter message exceeds the size limit")
        with output_lock:
            stdout.write("\x1e" + self.token + " " + payload + "\n")
            stdout.flush()

    def call(self, name, args, kwargs):
        request_id = uuid.uuid4().hex
        key = (self.token, request_id)
        reply = queue.Queue()
        with pending_lock:
            pending[key] = reply
        try:
            self.emit(
                {"kind": "call", "id": request_id, "name": name, "args": args, "kwargs": kwargs}
            )
            try:
                response = reply.get(timeout=self.rpc_timeout)
            except queue.Empty:
                raise TimeoutError("Host tool response timed out") from None
        finally:
            with pending_lock:
                pending.pop(key, None)
        if "error" in response:
            raise RuntimeError(response["error"])
        return response["value"]

    def submit(self, /, *args, **kwargs):
        if len(args) > len(self.fields):
            raise TypeError("Too many positional SUBMIT arguments")
        values = dict(zip(self.fields, args, strict=False))
        if values.keys() & kwargs.keys() or kwargs.keys() - set(self.fields):
            raise TypeError("Invalid SUBMIT arguments")
        values.update(kwargs)
        serialized = json.dumps(values, allow_nan=False)
        if len(serialized) > self.frame_limit // 2:
            raise ValueError("Interpreter submission exceeds the size limit")
        raise Submitted(json.loads(serialized))


def host_tool(name):
    """Call through the running cell: DSPy keeps the functions of the cell that imported it."""

    def call(*args, **kwargs):
        cell = running
        if cell is None:
            raise RuntimeError("Tool call belongs to a finished execution")
        return cell.call(name, args, kwargs)

    return call


def run(request):
    global running, installed_tools
    cell = running = Cell(request)
    limit = request["limit"]
    for name, wrapper in installed_tools.items():
        if namespace.get(name) is wrapper:
            del namespace[name]
    installed_tools = {name: host_tool(name) for name in request["tools"]}
    namespace.update(request["variables"])
    namespace.update(installed_tools)
    namespace["SUBMIT"] = cell.submit
    terminal = {"kind": "done"}
    try:
        with (
            contextlib.redirect_stdout(BoundedWriter(stdout, limit)),
            contextlib.redirect_stderr(BoundedWriter(stderr, limit)),
        ):
            exec(  # noqa: S102  # Isolated Daytona guest cell executor
                compile(request["code"], "<workspace>", "exec"), namespace
            )
    except Submitted as submission:
        terminal["submission"] = submission.args[0]
    except BaseException as error:
        budget = max(256, min(limit, cell.frame_limit // 16))
        frames = error.__traceback__
        terminal["error"] = {
            "name": type(error).__name__[:128],
            "message": str(error)[:budget],
            # The first frame is this function.
            "traceback": "".join(
                traceback.format_exception(type(error), error, frames and frames.tb_next)
            )[-budget:],
        }
    finally:
        running = None
    cell.emit(terminal)


threading.Thread(target=read_requests, daemon=True).start()
while (request := cells.get()) is not None:
    run(request)
