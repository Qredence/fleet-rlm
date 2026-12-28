"""Fixtures shared by every test module.

`api/` and `optimization/` add the ones that need the application. `support/` holds the fakes.
"""

import json
import os
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path

import dspy
import pytest

from fleet_rlm.config import Settings
from fleet_rlm.db import SessionFactory, create_db

# Failed assertions inside the fakes show their values, as they do in a test.
pytest.register_assert_rewrite("support")
from support.models import ModelServer  # noqa: E402


@pytest.fixture(autouse=True)
def no_decision_model_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skill routing and memory read these keys from the shell. Only live tests may spend them."""
    from fleet_rlm import llm

    llm.invalidate_gateway_cache()
    for env_key in (
        "NEON_AUTH_BASE_URL",
        "NEON_AUTH_JWKS_URL",
        "FLEET_NEON_AUTH_BASE_URL",
        "FLEET_NEON_AUTH_JWKS_URL",
        "FLEET_NEON_AUTH_REQUIRE_EMAIL_VERIFICATION",
        "FLEET_ADMIN_USER_IDS",
        "FLEET_MAX_CONCURRENT_TURNS_PER_USER",
    ):
        monkeypatch.delenv(env_key, raising=False)
    if os.getenv("FLEET_RUN_PHASE2_LIVE") != "1":
        for env_key in (
            "TYPESAFE_API_KEY",
            "NEON_AI_GATEWAY_BASE_URL",
            "NEON_AI_GATEWAY_TOKEN",
            "FLEET_NEON_AI_GATEWAY_BASE_URL",
            "FLEET_NEON_AI_GATEWAY_TOKEN",
        ):
            monkeypatch.delenv(env_key, raising=False)


@pytest.fixture(autouse=True)
def bundled_model_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """DSPy downloads its model catalog on first use. Tests read the copy it ships with."""
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")


_CACHE_UNSET = object()


@pytest.fixture(autouse=True)
def restore_dspy_cache() -> Iterator[None]:
    """Keep dspy.configure_cache mutations isolated without triggering lazy cache creation."""
    previous = dspy.__dict__.get("cache", _CACHE_UNSET)
    yield
    if dspy.__dict__.get("cache", _CACHE_UNSET) is not previous:
        with dspy._cache_lock:
            if previous is _CACHE_UNSET:
                dspy.__dict__.pop("cache", None)
            else:
                dspy.__dict__["cache"] = previous


@pytest.fixture
def model_server() -> Iterator[ModelServer]:
    """A local provider that answers every model list request with `reply`."""
    with ModelServer() as server:
        yield server


@pytest.fixture
def settings() -> Settings:
    """Settings that reach no real service."""
    return Settings(  # type: ignore[call-arg]
        _env_file=None,
        database_url="postgresql://localhost/unused",
        database_direct_url="postgresql://localhost/unused",
        daytona_api_key="offline",
        daytona_image="offline",
        llm_model="openai/gpt-4o-mini",
        sub_llm_model="openai/gpt-4o-mini",
        llm_api_key="offline",
        daytona_exec_timeout_seconds=20,
    )


@pytest.fixture
def isolated_settings() -> Settings:
    """Settings for a disposable, migrated Postgres branch. They never read backend/.env."""
    if os.getenv("FLEET_TEST_ISOLATED_DB") != "1":
        pytest.skip("Set FLEET_TEST_ISOLATED_DB=1 and both database URLs of a disposable branch")
    return Settings(  # type: ignore[call-arg]
        _env_file=None,
        daytona_api_key="offline",
        daytona_image="offline",
        llm_model="openai/gpt-4o-mini",
        sub_llm_model="openai/gpt-4o-mini",
        llm_api_key="offline",
    )


@pytest.fixture
async def db(isolated_settings: Settings) -> AsyncIterator[SessionFactory]:
    engine, factory = create_db(isolated_settings)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
def postgres(db: SessionFactory) -> SessionFactory:
    """`db` for modules that use that name for the package."""
    return db


def _split_lines(value: object) -> object:
    """Store multi-line text as a list of lines, so a prompt change reads as a line diff."""
    if isinstance(value, dict):
        return {key: _split_lines(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_split_lines(item) for item in value]
    if isinstance(value, str) and "\n" in value:
        return value.splitlines(keepends=True)
    return value


@pytest.fixture
def golden() -> Callable[[str, object], None]:
    """Compare a value with tests/golden/<name>.json. FLEET_UPDATE_GOLDEN=1 rewrites the file."""

    def check(name: str, value: object) -> None:
        path = Path(__file__).parent / "golden" / f"{name}.json"
        current = _split_lines(json.loads(json.dumps(value)))
        if os.getenv("FLEET_UPDATE_GOLDEN") == "1":
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n", "utf-8")
        assert current == json.loads(path.read_text("utf-8"))

    return check
