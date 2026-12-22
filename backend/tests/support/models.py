"""A local stand-in for a provider's model list."""

import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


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
