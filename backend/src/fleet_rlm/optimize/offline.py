"""Offline workspace program, tools and Daytona sandbox pool for RLM rollouts."""

import asyncio
import copy
import logging
import queue
import re
import threading
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import AsyncExitStack, ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, cast

import dspy
from dspy.primitives.code_interpreter import CodeExecutionError
from dspy.primitives.sandbox_guest import CALL_TOOL
from dspy.utils.exceptions import AdapterParseError

from .. import (
    interpreter,
    opt_datasets,
    rlm,
    skills,
    workspace_files,
)
from .. import tools as tool_api
from ..config import Settings
from ..opt_spec import (
    ProgramKind,
)

_LOG = logging.getLogger(__name__)


@dataclass
class _RolloutTelemetry(rlm.TurnTelemetry):
    web_calls: int = 0
    repeated_web_opens: int = 0
    web_exhausted: bool = False


@dataclass
class _SandboxSlot:
    sandbox: Any
    factory: Callable[..., interpreter.DaytonaCodeInterpreter]
    loop: asyncio.AbstractEventLoop


class _PoolInterpreterFactory:
    """DSPy reads instructions at construction. Each invocation owns a checked-out slot."""

    execution_instructions = interpreter.DaytonaCodeInterpreter.execution_instructions

    def __call__(self) -> Any:
        state = _ROLLOUT_STATE.get()
        if state is None or state.slot is None:
            raise RuntimeError("Daytona execution requires an active rollout")
        return state()


class _DaytonaSandboxPool:
    """Thread-safe pool of ephemeral Daytona sandboxes managed on a background event loop."""

    def __init__(self, slots: Sequence[_SandboxSlot], loop: asyncio.AbstractEventLoop) -> None:
        if not slots:
            raise ValueError("Daytona sandbox pool requires at least one sandbox slot")
        self.slots: tuple[_SandboxSlot, ...] = tuple(slots)
        self.loop = loop
        self.pool_size = len(self.slots)
        self._queue: queue.Queue[_SandboxSlot] = queue.Queue()
        for slot in self.slots:
            self._queue.put(slot)
        self.interpreter_factory: Callable[..., Any] = (
            self.slots[0].factory if self.pool_size == 1 else _PoolInterpreterFactory()
        )

    @contextmanager
    def checkout(self) -> Generator[_SandboxSlot]:
        slot = self._queue.get()
        try:
            yield slot
        finally:
            self._queue.put(slot)

    def run_coro[T](self, coro: Any) -> T:
        return cast(T, asyncio.run_coroutine_threadsafe(coro, self.loop).result())


class _OfflineWebResearch:
    """Deterministic recorded web_search/web_open matching skills/web-research host_tools.py."""

    def __init__(self, fixture: Mapping[str, Any], telemetry: _RolloutTelemetry) -> None:
        path = skills.bundled_skills_dir() / "web-research" / "SKILL.md"
        module = skills.load_host_module(skills._load_skill(path, bundled=True))
        self._web = module.WebResearch(self._fetch, limit=max(0, int(fixture.get("limit", 8))))
        self._searches: dict[str, list[dict[str, Any]]] = {
            str(k): list(v)
            for k, v in (fixture.get("searches") or {}).items()
            if isinstance(v, list)
        }
        self._pages: dict[str, dict[str, Any]] = {
            str(k): dict(v)
            for k, v in (fixture.get("pages") or {}).items()
            if isinstance(v, Mapping)
        }
        self._telemetry = telemetry
        self._opened_targets: set[str] = set()
        self._lock = threading.Lock()

    def _fetch(self, endpoint: str, payload: dict) -> dict:
        if endpoint == "search":
            return {
                "results": [
                    {
                        "title": str(item.get("title", "")),
                        "url": str(item.get("url", "")),
                        "content": str(item.get("snippet", item.get("content", ""))),
                    }
                    for item in self._match_search(payload["query"])[:5]
                    if isinstance(item, Mapping)
                ]
            }
        url = payload["urls"][0]
        page = self._match_page(url)
        if page is None:
            return {"results": []}
        if "error" in page:
            error = {"url": url, "error": str(page["error"])}
            if "error_code" in page:
                error["error_code"] = page["error_code"]
            return error
        content = str(page.get("markdown", page.get("raw_content", "")))
        return {"results": [{**page, "raw_content": content}]}

    def _match_search(self, query: str) -> list[dict[str, Any]]:
        cleaned = query.strip()
        if cleaned in self._searches:
            return self._searches[cleaned]
        folded = cleaned.casefold()
        for key, items in self._searches.items():
            if key != "*" and key.casefold() == folded:
                return items
        query_tokens = set(re.findall(r"\w+", folded))
        best_score = (0, 0)
        best_items: list[dict[str, Any]] | None = None
        for key, items in self._searches.items():
            if key == "*":
                continue
            key_folded = key.casefold()
            substr = int(key_folded in folded or folded in key_folded)
            key_tokens = set(re.findall(r"\w+", key_folded))
            overlap = len(query_tokens & key_tokens)
            score = (substr, overlap)
            if score > best_score and (substr or overlap > 0):
                best_score = score
                best_items = items
        if best_items is not None:
            return best_items
        return self._searches.get("*", [])

    def _match_page(self, url: str) -> dict[str, Any] | None:
        if url in self._pages:
            return self._pages[url]
        trimmed = url.rstrip("/")
        for candidate in (trimmed, f"{trimmed}/", tool_api.web_target("web_open", url)):
            if candidate and candidate in self._pages:
                return self._pages[candidate]
        for key, value in self._pages.items():
            if key != "*" and key.rstrip("/") == trimmed:
                return value
        return self._pages.get("*")

    def _observe(self, result: dict, url: str | None = None) -> dict:
        with self._lock:
            self._telemetry.web_calls += int(result["budget"]["requested"])
            self._telemetry.web_exhausted |= result.get("error_code") == "allowance_exhausted"
            if url and "markdown" in result and not result.get("reused"):
                target = tool_api.web_target("web_open", url) or url.strip()
                if target in self._opened_targets:
                    self._telemetry.repeated_web_opens += 1
                self._opened_targets.add(target)
        return result

    def web_search(self, query: str) -> dict:
        return self._observe(self._web.web_search(query))

    def web_open(self, url: str) -> dict:
        return self._observe(self._web.web_open(url), url)


@dataclass
class _RolloutState:
    rlm: dspy.RLM
    settings: Settings
    sub_lm: dspy.BaseLM
    telemetry: _RolloutTelemetry
    budget: rlm.DelegationBudget
    depth: int
    workspace: dict[str, Any]
    slot: _SandboxSlot | None
    web_session: _OfflineWebResearch | None

    def invoke(self, task: str, prior_turns=()) -> dspy.Prediction:
        token = _ROLLOUT_STATE.set(self)
        try:
            return rlm.invoke_workspace(
                self.rlm,
                task,
                settings=self.settings,
                child_lm=self.sub_lm if self.depth else None,
                prior_turns=prior_turns,
                interpreter_factory=self if self.slot else None,
                **self.workspace,
            )
        finally:
            _ROLLOUT_STATE.reset(token)

    @property
    def execution_instructions(self) -> str:
        assert self.slot is not None
        return getattr(
            self.slot.factory,
            "execution_instructions",
            interpreter.DaytonaCodeInterpreter.execution_instructions,
        )

    def __call__(self):
        assert self.slot is not None
        return self.slot.factory(on_execution=self.observe_execution, on_tool=self.observe_tool)

    async def observe_execution(self, _code: str, execute: Callable[[], Any]) -> Any:
        try:
            return await execute()
        except CodeExecutionError as error:
            self.telemetry.python_error(str(error))
            raise

    async def observe_tool(
        self, name: str, args: list, kwargs: dict, invoke: Callable[[], Any]
    ) -> Any:
        token = _ROLLOUT_STATE.set(self)
        try:
            if name == CALL_TOOL and kwargs.get("tool") == "spawn_agent":
                return await asyncio.to_thread(
                    _offline_spawn_agent, **(kwargs.get("arguments") or {})
                )
            self.budget.observe(name, args, kwargs, self.telemetry)
            return await invoke()
        finally:
            _ROLLOUT_STATE.reset(token)


_ROLLOUT_STATE: ContextVar[_RolloutState | None] = ContextVar(
    "fleet_optimize_rollout_state", default=None
)


def _offline_spawn_agent(task: str) -> dict[str, Any]:
    """Delegate one distinct subtask to an isolated RLM.

    Reuse its returned answer and artifact paths in later steps.
    """
    state = _ROLLOUT_STATE.get()
    if state is None:
        raise CodeExecutionError("spawn_agent is unavailable outside an active workspace rollout")
    if "spawn_agent" not in state.rlm.tools:
        raise CodeExecutionError("spawn_agent is disabled for this task")
    state.budget.child(state.depth, state.settings.rlm_max_depth, state.telemetry)
    return rlm.child_output(replace(state, depth=state.depth + 1).invoke(task))


def _web_unavailable(state: _RolloutState | None) -> dict[str, Any]:
    if state is not None:
        state.telemetry.web_calls += 1
    return {
        "error": "Web research tools are not enabled for this task.",
        "error_code": "tool_unavailable",
        "budget": {"used": 0, "limit": 0, "requested": False},
    }


def _offline_web_search(query: str) -> dict[str, Any]:
    """Find public sources. Returns titles, URLs and excerpts for discovery."""
    state = _ROLLOUT_STATE.get()
    if state is None or state.web_session is None:
        return _web_unavailable(state)
    return state.web_session.web_search(query)


def _offline_web_open(url: str) -> dict[str, Any]:
    """Read a public page. Returns source URL and Markdown or an extraction error."""
    state = _ROLLOUT_STATE.get()
    if state is None or state.web_session is None:
        return _web_unavailable(state)
    return state.web_session.web_open(url)


def _build_offline_tools(
    *, include_web_tools: bool, include_spawn: bool = True
) -> list[Callable | dspy.Tool]:
    tools: list[Callable | dspy.Tool] = []
    if include_spawn:
        tools.append(dspy.Tool(_offline_spawn_agent, name="spawn_agent"))
    if include_web_tools:
        tools.extend(
            [
                dspy.Tool(_offline_web_search, name="web_search"),
                dspy.Tool(_offline_web_open, name="web_open"),
            ]
        )
    return tools


class _OfflineWorkspaceProgram(dspy.Module):
    """Full-fidelity offline RLM wrapper preserving GEPA signature.equals invariants."""

    def __init__(
        self,
        settings: Settings,
        *,
        sub_lm: dspy.BaseLM | None = None,
        optimized_state: dict[str, Any] | None = None,
        pool: _DaytonaSandboxPool | None = None,
        include_web_tools: bool = False,
        case_specs: Mapping[str, opt_datasets.CaseSpec] | None = None,
    ) -> None:
        super().__init__()
        self._settings = settings
        self._pool = pool
        self._case_specs: dict[str, opt_datasets.CaseSpec] = dict(case_specs or {})
        offline_tools = _build_offline_tools(
            include_web_tools=include_web_tools,
            include_spawn=not self._case_specs
            or any(spec.enable_spawn_agent for spec in self._case_specs.values()),
        )
        self.rlm = rlm.build_program(
            settings.model_copy(update={"optimized_program_path": None}),
            offline_tools,
            sub_lm=sub_lm,
            optimized_state=optimized_state,
        )

        assert self.rlm.sub_lm is not None
        self._sub_lm = self.rlm.sub_lm

    @property
    def generate_action(self) -> dspy.Predict:
        return self.rlm.generate_action

    @property
    def extract(self) -> dspy.Predict:
        return self.rlm.extract

    def __deepcopy__(self, memo: dict[int, Any]) -> "_OfflineWorkspaceProgram":
        copied = copy.copy(self)
        memo[id(self)] = copied
        copied._compiled = getattr(self, "_compiled", False)
        copied.callbacks = copy.deepcopy(getattr(self, "callbacks", []), memo)
        copied.history = copy.deepcopy(getattr(self, "history", []), memo)
        copied.rlm = self.rlm.deepcopy()
        return copied

    def _stage_case_skills(
        self,
        slot: _SandboxSlot,
        spec: opt_datasets.CaseSpec | None,
        active_skills: str,
    ) -> str:
        if spec is None or not spec.skill_names or self._pool is None:
            return active_skills
        # Align with optimize/datasets.py so settings.skills_dir overrides are preserved.
        by_name = skills.SkillRegistry.discover(self._settings).pin_names()
        resolved = [by_name[name] for name in spec.skill_names if name in by_name]
        if not resolved:
            return active_skills
        skill_dirs = self._pool.run_coro(
            workspace_files.stage_bundled_skill_files(
                slot.sandbox,
                resolved,
                timeout=self._settings.daytona_exec_timeout_seconds,
            )
        )
        if not skill_dirs or len(resolved) != len(spec.skill_names):
            return active_skills
        if not active_skills:
            return skills.render_active_skills(resolved, skill_dirs=skill_dirs)
        return skills.inject_skill_dirs(active_skills, resolved, skill_dirs)

    def forward(
        self,
        task: str,
        files_manifest: list[dict[str, Any]] | None = None,
        memories: list[str] | None = None,
        active_skills: str = "",
        prior_turns: list[dict[str, str]] | None = None,
        project_instructions: str = "",
        *,
        case_id: str | None = None,
        input_files: Mapping[str, bytes] | None = None,
        web_fixtures: Mapping[str, Any] | None = None,
        enable_web_tools: bool | None = None,
        enable_spawn_agent: bool | None = None,
        verify_action_failure: bool = False,
    ) -> dspy.Prediction:
        started = time.monotonic()
        resolved_manifest = list(files_manifest or [])

        spec = self._case_specs.get(case_id) if case_id is not None else None
        staged_files: dict[str, bytes] = {}
        resolved_web: dict[str, Any] | None = None
        if spec is not None:
            staged_files, resolved_web = opt_datasets.resolve_case_fixtures(spec)
        if input_files:
            staged_files.update(input_files)
        if web_fixtures is not None:
            resolved_web = dict(web_fixtures)

        web_enabled = (
            enable_web_tools
            if enable_web_tools is not None
            else (spec.enable_web_tools if spec is not None else resolved_web is not None)
        )
        spawn_enabled = (
            enable_spawn_agent
            if enable_spawn_agent is not None
            else (spec.enable_spawn_agent if spec is not None else True)
        )

        telemetry = _RolloutTelemetry()
        web_session = _OfflineWebResearch(resolved_web or {}, telemetry) if web_enabled else None
        collected_artifacts: dict[str, bytes] = {}

        resolved_skills = active_skills
        with self._pool.checkout() if self._pool else nullcontext(None) as slot:
            if slot is not None and self._pool is not None:
                staged_manifest = self._pool.run_coro(
                    workspace_files.stage_workspace_bytes(
                        slot.sandbox,
                        staged_files,
                        timeout=self._settings.daytona_exec_timeout_seconds,
                    )
                )
                if staged_files or not resolved_manifest:
                    resolved_manifest = staged_manifest
                resolved_skills = self._stage_case_skills(slot, spec, resolved_skills)

            scoped = rlm.scope_tools(self.rlm, spawn_enabled, web_enabled)
            state = _RolloutState(
                rlm=scoped,
                settings=self._settings,
                sub_lm=self._sub_lm,
                telemetry=telemetry,
                budget=rlm.DelegationBudget(self._settings.rlm_max_llm_calls),
                depth=0,
                workspace=dict(
                    files_manifest=resolved_manifest,
                    memories=list(memories or []),
                    active_skills=resolved_skills,
                    project_instructions=project_instructions,
                ),
                slot=slot,
                web_session=web_session,
            )
            try:
                result = state.invoke(task, prior_turns or ())
            except AdapterParseError:
                # GEPA needs the original exception for native format feedback.
                if not verify_action_failure or telemetry.completion != "action_format_error":
                    raise
                telemetry.elapsed_ms = round((time.monotonic() - started) * 1000, 3)
                return dspy.Prediction(telemetry=telemetry)

            trajectory = list(getattr(result, "trajectory", []) or [])
            telemetry.record_completion(result, local=slot is None)

            if slot is not None and self._pool is not None:
                collected_artifacts = self._pool.run_coro(
                    workspace_files.collect_workspace_artifacts(
                        slot.sandbox, {}, settings=self._settings
                    )
                )

            telemetry.elapsed_ms = round((time.monotonic() - started) * 1000, 3)
            return dspy.Prediction(
                answer=str(getattr(result, "answer", "")),
                artifact_paths=list(getattr(result, "artifact_paths", []) or []),
                artifacts=collected_artifacts,
                telemetry=telemetry,
                history=getattr(result, "history", None),
                trajectory=trajectory,
                final_reasoning=getattr(result, "final_reasoning", None),
            )


@contextmanager
def _ephemeral_daytona_pool(
    settings: Settings,
    *,
    pool_size: int = 1,
) -> Generator[_DaytonaSandboxPool]:
    """Provision a pool of ephemeral Daytona sandboxes and always delete all of them."""
    if pool_size < 1:
        raise ValueError("pool_size must be at least 1")
    ready: Future[_DaytonaSandboxPool] = Future()
    release: Future[None] = Future()

    async def lifecycle() -> None:
        loop = asyncio.get_running_loop()
        async with AsyncExitStack() as stack:
            daytona = await stack.enter_async_context(interpreter.make_daytona_client(settings))
            slots = []
            for _ in range(pool_size):
                sandbox = await stack.enter_async_context(
                    interpreter.ephemeral_sandbox(daytona, settings)
                )
                factory = interpreter.make_interpreter_factory(sandbox, settings, loop)
                slots.append(_SandboxSlot(sandbox, factory, loop))
            ready.set_result(_DaytonaSandboxPool(slots, loop))
            await asyncio.wrap_future(release)

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="fleet-optimize-daytona") as worker:
        finished = worker.submit(lambda: asyncio.run(lifecycle()))
        failed = True
        try:
            wait((ready, finished), return_when=FIRST_COMPLETED)
            if not ready.done():
                finished.result()  # Startup failed: raise its error.
            yield ready.result()
            failed = False
        finally:
            release.set_result(None)
            error = finished.exception()
            if error and not failed:
                raise error
            if error and ready.done():
                _LOG.warning("Daytona cleanup failed after optimization error", exc_info=error)


@contextmanager
def _ephemeral_daytona_interpreter(
    settings: Settings,
) -> Generator[Callable[..., interpreter.DaytonaCodeInterpreter]]:
    """Run an ephemeral Daytona sandbox on a background event loop and always delete it."""
    with _ephemeral_daytona_pool(settings, pool_size=1) as pool:
        yield pool.interpreter_factory


class _CorrectiveActionXMLAdapter(rlm.WorkspaceAdapter):
    def on_action_error(self, error, signature, inputs) -> None:
        # DSPy matches terminal format failures to the declared predictor by
        # signature identity. The runtime and retry each derive a per-call signature.
        state = _ROLLOUT_STATE.get()
        if state is not None and state.depth == 0 and error.lm_response.strip():
            state.telemetry.completion = "action_format_error"
            state.telemetry.root_actions = max(0, int(inputs["iteration"].split("/")[0]) - 1)
        declared_signature = state.rlm.generate_action.signature if state is not None else signature
        # AdapterParseError's annotation describes an instance, but DSPy stores a class.
        error.signature = cast(dspy.Signature, declared_signature)


@contextmanager
def _rlm_execution_context(
    settings: Settings,
    root_lm: dspy.BaseLM,
    *,
    program_kind: ProgramKind,
    local_interpreter: bool,
    num_threads: int | None = None,
) -> Generator[_DaytonaSandboxPool | None]:
    with ExitStack() as stack:
        options: dict[str, Any] = {}
        pool = None
        if program_kind == "rlm":
            options["adapter"] = _CorrectiveActionXMLAdapter()
            if not local_interpreter:
                pool = stack.enter_context(
                    _ephemeral_daytona_pool(settings, pool_size=max(1, min(num_threads or 2, 4)))
                )
                options["interpreter_factory"] = pool.interpreter_factory
        with dspy.context(lm=root_lm, track_usage=True, **options):
            yield pool
