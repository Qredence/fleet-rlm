"""Local stand-ins and callbacks for model requests in tests."""

import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import dspy
from dspy.utils import BaseCallback


class ModelServer:
    """Answers every GET with `status` and `reply`, and records what it was asked."""

    def __init__(self) -> None:
        self.status = 200
        self.reply: Any = {}
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.before_reply: Callable[[], object] = lambda: None
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                server.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                server.before_reply()
                raw = server.reply
                body = raw if isinstance(raw, bytes) else json.dumps(raw).encode()
                self.send_response(server.status)
                if server.status == 302:
                    self.send_header("Location", f"{server.url}/elsewhere")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: Any) -> None:
                pass

        self._http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._http.server_port}/v1"

    def __enter__(self) -> "ModelServer":
        threading.Thread(target=self._http.serve_forever, args=(0.01,), daemon=True).start()
        return self

    def __exit__(self, *_error: Any) -> None:
        self._http.shutdown()
        self._http.server_close()


class PromptCapture(BaseCallback):
    """Collect typed LM15 requests sent through a DSPy LM during tests."""

    def __init__(self) -> None:
        self.requests: list[dspy.lm15.Request] = []

    def on_lm_start(self, call_id: str, instance: Any, inputs: dict[str, Any]) -> None:
        del call_id, instance
        prompt = inputs.get("prompt")
        if isinstance(prompt, dspy.lm15.Request):
            self.requests.append(prompt)

    def last_user_text(self) -> str:
        return "".join(
            part.text
            for part in self.requests[-1].messages[-1].parts
            if isinstance(part, dspy.lm15.TextPart)
        )

    def first_text(self) -> str:
        request = self.requests[0]
        return (request.system or "") + "".join(
            part.text
            for message in request.messages
            for part in message.parts
            if isinstance(part, dspy.lm15.TextPart)
        )
