"""Signed-in people and an in-memory provider table for the account tests."""

import socket
from contextlib import asynccontextmanager
from dataclasses import is_dataclass, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

from pydantic import SecretStr

from fleet_rlm import api, db
from fleet_rlm.auth import AuthError, Principal
from fleet_rlm.interpreter import AuthenticationError, NotFoundError

ALICE = Principal(user_id="neon:alice", is_admin=False, auth_kind="neon_jwt", email="a@test")
BOB = Principal(user_id="neon:bob", is_admin=False, auth_kind="neon_jwt", email="b@test")
CAROL = Principal(user_id="neon:carol", is_admin=True, auth_kind="neon_jwt", email="c@test")

ALICE_AUTH = {"Authorization": "Bearer jwt-alice"}
BOB_AUTH = {"Authorization": "Bearer jwt-bob"}
CAROL_AUTH = {"Authorization": "Bearer jwt-carol"}
ADMIN_TOKEN = "break-glass-admin"
ADMIN_TOKEN_AUTH = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


class _FakeVerifier:
    def __init__(self, mapping: dict[str, Principal]) -> None:
        self._mapping = mapping

    async def verify(self, token: str) -> Principal:
        if token in self._mapping:
            return self._mapping[token]
        raise AuthError(401, "Invalid bearer token")


def enable_neon_auth(runtime, *, admin_token: str | None = ADMIN_TOKEN) -> None:
    neon_settings = runtime.settings.model_copy(
        update={
            "api_bearer_token": None,
            "provider_admin_token": SecretStr(admin_token) if admin_token else None,
            "neon_auth_base_url": "https://auth.example.neon.tech/neondb/auth",
            "neon_auth_jwks_url": "https://auth.example.neon.tech/neondb/auth/.well-known/jwks.json",
            "admin_user_ids": frozenset({CAROL.user_id}),
        }
    )
    updates = {
        "settings": neon_settings,
        "auth_verifier": _FakeVerifier(
            {
                "jwt-alice": ALICE,
                "jwt-bob": BOB,
                "jwt-carol": CAROL,
            }
        ),
    }
    api.app.state.runtime = (
        replace(runtime, **updates)
        if is_dataclass(runtime) and not isinstance(runtime, type)
        else SimpleNamespace(**(vars(runtime) | updates))
    )


class MemoryProviders:
    """The provider and settings tables, kept in memory."""

    def __init__(self) -> None:
        self.rows: dict[UUID, db.LLMProvider] = {}
        self.overrides: dict[str, object] = {}

    async def get_overrides(self, _sessionmaker) -> dict[str, object]:
        return dict(self.overrides)

    async def update_overrides(self, _sessionmaker, changes) -> dict[str, object]:
        for value in changes.values():
            provider_id = db.model_provider_id(value)
            if provider_id is not None and provider_id not in self.rows:
                raise db.ProviderConflictError("The selected provider no longer exists")
        merged = self.overrides | changes
        self.overrides = {name: value for name, value in merged.items() if value is not None}
        return dict(self.overrides)

    async def list(self, _sessionmaker, *, owner) -> list[db.LLMProvider]:
        rows = (row for row in self.rows.values() if row.owner_user_id == owner)
        return sorted(rows, key=lambda row: (row.name, row.id))

    async def get(self, _sessionmaker, provider_id, *, owner) -> db.LLMProvider | None:
        row = self.rows.get(provider_id)
        return row if row is not None and row.owner_user_id == owner else None

    async def create(self, _sessionmaker, *, owner, **values) -> db.LLMProvider:
        now = datetime.now(UTC)
        row = db.LLMProvider(
            id=uuid4(), owner_user_id=owner, created_at=now, updated_at=now, **values
        )
        self.rows[row.id] = row
        return row

    async def update(
        self, _sessionmaker, provider_id, *, owner, expected_updated_at=None, **values
    ):
        row = await self.get(_sessionmaker, provider_id, owner=owner)
        if row is not None:
            if expected_updated_at not in (None, row.updated_at):
                raise db.ProviderConflictError("Provider changed during the request; retry")
            for key, value in values.items():
                setattr(row, key, value)
            row.updated_at = datetime.now(UTC)
        return row

    async def delete(self, _sessionmaker, provider_id, *, owner) -> db.LLMProvider | None:
        if await self.get(_sessionmaker, provider_id, owner=owner) is None:
            return None
        if owner is None:
            db.providers._guard_provider_removal(self.overrides, provider_id)
        return self.rows.pop(provider_id, None)


def public_address(host: str, port: int, **_kwargs):
    """Resolve test names to a public address without a network."""
    address = "127.0.0.1" if host == "localhost" else host
    address = address if address[0].isdigit() else "93.184.216.34"
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]


class UserDaytona:
    """The Daytona accounts that users' keys open. Every call notes the key it was made with."""

    permissions = ("write:sandboxes", "delete:sandboxes", "write:images", "delete:images")

    def __init__(self, sandbox) -> None:
        self.sandbox = sandbox
        self.calls: list[tuple[str, str]] = []
        self.open = 0
        # Keys that Daytona rejects, and the state of the image in every account.
        self.revoked: set[str] = set()
        self.image: SimpleNamespace | None = None
        self.build_error: Exception | None = None

    def made(self, action: str) -> list[str]:
        """The keys this action was called with."""
        return [key for name, key in self.calls if name == action]

    @asynccontextmanager
    async def client(self, settings):
        key = settings.daytona_api_key.get_secret_value()
        assert key, "a user's client must never open without their key"

        def call(action, result):
            async def run(*_args, **_options):
                self.calls.append((action, key))
                if key in self.revoked:
                    raise AuthenticationError("Unauthorized", status_code=401)
                return result() if callable(result) else result

            return run

        def image():
            if self.image is None:
                raise NotFoundError("No such image", status_code=404)
            return self.image

        def build():
            if self.build_error is not None:
                raise self.build_error
            self.image = SimpleNamespace(id="img_1", status="building", error=None, last_build=None)
            return self.image

        # The last part of a test key names its Daytona project.
        info = SimpleNamespace(
            project_id=key.rsplit("-", 1)[-1], project_permissions=self.permissions
        )
        self.open += 1
        try:
            yield SimpleNamespace(
                v2=SimpleNamespace(
                    current_api_key=call("current_api_key", info),
                    get=call("get", self.sandbox),
                    delete=call("delete", None),
                    find_by_name=call("find_by_name", ()),
                    images=SimpleNamespace(
                        get=call("images.get", image),
                        delete=call("images.delete", None),
                        build_from_context=call("images.build", build),
                    ),
                )
            )
        finally:
            self.open -= 1
