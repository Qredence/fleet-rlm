"""Local provider responses, model request capture and scripted DSPy decisions."""

from __future__ import annotations

import json
import threading
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

import dspy
from dspy.clients.base_lm import BaseLM
from dspy.lm15 import Message, Response, Usage
from dspy.utils import BaseCallback

from fleet_rlm.skills import router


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

    def __enter__(self) -> ModelServer:
        threading.Thread(target=self._http.serve_forever, args=(0.01,), daemon=True).start()
        return self

    def __exit__(self, *_error: Any) -> None:
        self._http.shutdown()
        self._http.server_close()


class PromptCapture(BaseCallback):
    """Collect typed LM15 requests sent through a DSPy LM during tests."""

    def __init__(self) -> None:
        self.requests: list[dspy.lm15.Request] = []
        self.prompts: list[dspy.lm15.Request | str] = []

    def on_lm_start(self, call_id: str, instance: Any, inputs: dict[str, Any]) -> None:
        del call_id, instance
        prompt = inputs.get("prompt")
        if isinstance(prompt, dspy.lm15.Request):
            self.requests.append(prompt)
            self.prompts.append(prompt)
        elif isinstance(prompt, str):
            self.prompts.append(prompt)

    def messages(self, index: int) -> list[dict[str, str]]:
        prompt = self.prompts[index]
        if isinstance(prompt, str):
            return [{"role": "user", "content": prompt}]
        entries: list[dict[str, str]] = []
        if prompt.system is not None:
            entries.append({"role": "system", "content": prompt.system})
        for message in prompt.messages:
            text = "".join(
                part.text for part in message.parts if isinstance(part, dspy.lm15.TextPart)
            )
            entries.append({"role": message.role, "content": text})
        return entries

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


class FakeSkillLM(BaseLM):
    supports_decision_requests = True

    def __init__(self, registry, route):
        super().__init__(model="typesafe:jev-1.14.0", cache=True)
        self.names = {router._field_name(skill): skill.name for skill in registry.skills}
        self.route = route

    def __call__(self, request, **kwargs):
        task = json.loads(request.messages[0].parts[0].value["inputs"]["task"])
        answers = {
            field: {"noul": self.route(task, self.names[field])}
            for field in request.config.extensions["questions"]
        }
        return SimpleNamespace(provider_data={"typesafe": {"answers": answers}})


class FakeMemoryLM(BaseLM):
    """Answer the memory gate with a scripted probability that a turn is worth saving."""

    supports_decision_requests = True

    def __init__(self, *, remember: float = 0.9, other: float = 0.1):
        super().__init__(model="typesafe:jev-latest", cache=True)
        self.remember, self.other = remember, other

    def __call__(self, request, **kwargs):
        task = request.messages[0].parts[0].value["inputs"]["task"]
        answers = {
            "worth_saving": {"noul": self.remember if "Remember" in task else self.other},
            "action": {
                "probabilities": {"insert": 0.85, "update": 0.10, "skip": 0.05},
                "confidence": 0.85,
            },
        }
        return SimpleNamespace(provider_data={"typesafe": {"answers": answers}})


def write_skill(root, name, description="Analyze CSV data"):
    path = root / name / "SKILL.md"
    path.parent.mkdir()
    path.write_text(
        f"---\nname: {name}\ndescription: {description}\n"
        "allowed_tools: [inspect_csv, retrieve]\nmcp_servers: [catalog]\n---\n"
        "Inspect the CSV header.\n\n---\nBody after the horizontal rule.\n",
        encoding="utf-8",
    )
    return path


def skill_decisions(predictor, scores):
    decisions = {}
    for field, info in predictor.signature.output_fields.items():
        name = (
            info.annotation.criteria()["true"]
            .removeprefix("The current request needs this workflow: ")
            .partition(":")[0]
        )
        probability = scores.get(name, 0.05)
        decisions[field] = info.annotation(
            value=probability >= predictor.fields[field]["threshold"],
            probability=probability,
            confidence=0.9,
        )
    return dspy.Prediction(**decisions)


class BlockedModel:
    """A request-owned LM whose call blocks its worker thread until `release` is set."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.closed = threading.Event()
        model = self

        class Engine:
            def complete(self, request):
                model.entered.set()
                model.release.wait(timeout=10)
                return Response(
                    id=None,
                    model=request.model,
                    message=Message.assistant(
                        "<plan>\nLate\n</plan>\n<code>\nSUBMIT('late', [])\n</code>"
                    ),
                    finish_reason="stop",
                    usage=Usage(),
                )

        class OwnedLM(dspy.BaseLM):
            def close(self) -> None:
                model.closed.set()

        self.lm = OwnedLM(
            model="openai/gpt-4o-mini", model_type="chat", cache=False, engine=Engine()
        )

    @asynccontextmanager
    async def open_chat_model(
        self, *_args, owned_lms=None, **_kwargs
    ) -> AsyncGenerator[tuple[dspy.BaseLM, str]]:
        """Stand in for model_access.open_chat_model, including deferred closing."""
        if owned_lms is not None:
            owned_lms.track(self.lm)
        try:
            yield self.lm, "blocked · gpt-4o-mini"
        finally:
            if owned_lms is None or not owned_lms.is_deferred(self.lm):
                self.lm.close()


class IdleInterpreter:
    """An interpreter that runs nothing."""

    execution_instructions = "Execute Python in /workspace."

    def __init__(self, on_abort: Callable[[], object] = lambda: None, **_kwargs) -> None:
        self.tools: dict[str, Callable] = {}
        self.output_fields: list = []
        self._on_abort = on_abort

    def start(self) -> None:
        return None

    def execute(self, code: str, variables=None) -> str:
        del code, variables
        return ""

    def shutdown(self) -> None:
        return None

    async def abort(self) -> None:
        self._on_abort()
