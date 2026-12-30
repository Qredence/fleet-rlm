"""In-memory responses for HTTP scenarios and helpers for disposable Postgres fixtures."""

from __future__ import annotations

import hashlib
import socket
from contextlib import asynccontextmanager
from dataclasses import is_dataclass, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

from pydantic import SecretStr

from fleet_rlm import api, db, llm
from fleet_rlm.auth import AuthError, Principal
from fleet_rlm.config import WORKSPACE_USER_ID
from fleet_rlm.db import StagedFile, StoredObject
from fleet_rlm.db.projects import policy_snapshot
from fleet_rlm.interpreter import AuthenticationError, NotFoundError
from fleet_rlm.storage import StorageIntegrityError, StorageObjectMissing

AUTH = {"Authorization": "Bearer offline-token"}

PAYLOAD = {
    "pinned_skills": ["table"],
    "messages": [
        {"role": "user", "parts": [{"type": "text", "text": "Previous question"}]},
        {"role": "assistant", "parts": [{"type": "text", "text": "Previous answer"}]},
        {
            "role": "user",
            "parts": [{"type": "file"}, {"type": "text", "text": "Analyze @table"}],
        },
    ],
}


class OfflineStore:
    def __init__(self):
        now = datetime.now(UTC)
        self.project_id = uuid4()
        self.project = db.Project(
            id=self.project_id,
            name="Test project",
            revision=0,
            instructions="",
            skill_allowlist=None,
            default_pins=[],
            policy_version=0,
            created_at=now,
            archived_at=None,
        )
        self.projects: dict[UUID, db.Project] = {self.project_id: self.project}
        self.project_members: set[tuple[UUID, str]] = {(self.project_id, WORKSPACE_USER_ID)}
        self.session_id = uuid4()
        self.session = db.Session(
            id=self.session_id,
            project_id=self.project_id,
            title="Test session",
            daytona_sandbox_id="test-sandbox",
            deleting=False,
            model_override=None,
            created_at=now,
            updated_at=now,
        )
        self.sessions: dict[UUID, db.Session] = {self.session_id: self.session}
        self.active_by_session: dict[UUID, UUID] = {}
        self.checkouts = 0
        self.files: dict[tuple[UUID, str], db.File] = {}
        self.memories: dict[UUID, db.Memory] = {}
        self.ui_messages_by_session: dict[UUID, list[dict]] = {}
        self.statements = []
        self.workspace_overrides = {}
        self.skills: dict[tuple[UUID | None, str], bytes] = {}
        self.accounts: dict[str, db.UserAccount] = {}

    @property
    def active(self) -> UUID | None:
        return self.active_by_session.get(self.session_id)

    @active.setter
    def active(self, value: UUID | None) -> None:
        if value is None:
            self.active_by_session.pop(self.session_id, None)
        else:
            self.active_by_session[self.session_id] = value

    async def get_user_account(self, _sessionmaker, user_id):
        return self.accounts.get(user_id)

    def _account(self, user_id):
        return self.accounts.setdefault(user_id, db.UserAccount(user_id=user_id, models={}))

    async def update_user_models(self, _sessionmaker, user_id, changes):
        account = self._account(user_id)
        merged = {**account.models, **changes}
        account.models = {role: model for role, model in merged.items() if model is not None}
        return account.models

    async def set_tavily_key(self, _sessionmaker, user_id, ciphertext, hint):
        account = self._account(user_id)
        account.tavily_key_ciphertext, account.tavily_key_hint = ciphertext, hint

    async def set_daytona_key(self, _sessionmaker, user_id, key):
        account = self._account(user_id)
        if self.active_by_session:
            raise db.AccountConflictError("Wait for the running turn to finish, then try again.")
        held = []
        if key is None or key.project_id != account.daytona_project_id:
            held = [
                db.accounts.unlink_sandbox(session)
                for session in self.sessions.values()
                if session.sandbox_user_id == user_id
            ]
            for name in ("image_id", "image_name", "image_status", "image_error"):
                setattr(account, name, None)
        account.daytona_key_ciphertext = key and key.ciphertext
        account.daytona_key_hint = key and key.hint
        account.daytona_project_id = key and key.project_id
        return held

    async def save_image(
        self, _sessionmaker, user_id, *, daytona_project_id, name, image_id, status, error=None
    ):
        account = self._account(user_id)
        if account.daytona_project_id == daytona_project_id:
            account.image_name, account.image_id = name, image_id
            account.image_status, account.image_error = status, error

    async def list_installed_skills(self, _db, project_id=None):
        by_name: dict[str, bytes] = {}
        ordered = sorted(self.skills.items(), key=lambda item: (item[0][1], item[0][0] is None))
        for (pid, name), content in ordered:
            if pid is None or (project_id is not None and pid == project_id):
                by_name.setdefault(name, content)
        return [by_name[name] for name in sorted(by_name)]

    async def install_skill(self, _db, name, content, project_id=None):
        if self.skills.get((project_id, name)) == content:
            return
        for (pid, existing_name), existing in self.skills.items():
            if existing_name != name:
                continue
            conflict = pid is None if project_id is None else pid in (None, project_id)
            if conflict and existing != content:
                raise db.SkillConflictError(f"Skill '{name}' already exists")
        self.skills[(project_id, name)] = content

    async def delete_global_skill(self, _db, name):
        return self.skills.pop((None, name), None) is not None

    @asynccontextmanager
    async def __call__(self):
        self.checkouts += 1
        try:
            yield self
        finally:
            self.checkouts -= 1

    @asynccontextmanager
    async def begin(self):
        async with self():
            yield self

    async def get(self, model, identity, **_options):
        if model is db.Project:
            return self.projects.get(identity)
        if model is db.Session:
            return self.sessions.get(identity)
        if model is db.Memory:
            return self.memories.get(identity)
        return None

    async def delete(self, record):
        assert isinstance(record, db.Session)
        self.sessions.pop(record.id)
        self.active_by_session.pop(record.id, None)
        self.files = {key: file for key, file in self.files.items() if key[0] != record.id}

    def _member_projects(self, user_id: str | None) -> set[UUID]:
        if user_id is None:
            return set(self.projects)
        return {pid for pid, uid in self.project_members if uid == user_id}

    def _member_user_param(self, params: dict) -> str | None:
        for key, value in params.items():
            if key.startswith("user_id") and isinstance(value, str):
                return value
        return None

    async def execute(self, query):
        assert self.checkouts > 0
        self.statements.append(query)
        if getattr(query, "is_select", False):
            if query.column_descriptions[0]["type"] is db.Session:
                params = query.compile().params
                session = self.sessions.get(params["id_1"])
                if session and (session.project_id, params["user_id_1"]) in self.project_members:
                    return [(session, None)]
                return []
            assert [col["name"] for col in query.column_descriptions] == ["id", "project_id"]
            return [
                SimpleNamespace(id=row.id, project_id=row.project_id)
                for row in self.sessions.values()
            ]
        return []

    async def commit(self):
        pass

    async def rollback(self):
        pass

    async def scalars(self, query):
        compiled = query.compile()
        sql = str(compiled)
        params = compiled.params
        limit = query._limit_clause.value if query._limit_clause is not None else None
        entity = query.column_descriptions[0]["entity"]
        col_name = query.column_descriptions[0].get("name")
        if entity is db.ProjectMember and col_name == "project_id":
            uid = self._member_user_param(params)
            if uid is None:
                return []
            ids = self._member_projects(uid)
            for key, value in params.items():
                if key.startswith("project_id") and isinstance(value, (list, tuple, set)):
                    ids &= set(value)
                elif key.startswith("project_id") and isinstance(value, UUID):
                    ids &= {value}
            return list(ids)
        if entity is db.Project:
            rows = sorted(self.projects.values(), key=lambda item: item.id, reverse=True)
            if "project_members" in sql:
                allowed = self._member_projects(self._member_user_param(params))
                rows = [item for item in rows if item.id in allowed]
            if "projects.archived_at IS NULL" in sql:
                rows = [item for item in rows if item.archived_at is None]
            elif "projects.archived_at IS NOT NULL" in sql:
                rows = [item for item in rows if item.archived_at is not None]
            return rows[:limit] if limit is not None else rows
        if entity is db.Memory:
            rows = list(self.memories.values())
            if "id_1" in params:
                rows = [item for item in rows if item.id == params["id_1"]]
            if source := params.get("origin_session_id_1"):
                rows = [item for item in rows if item.origin_session_id == source]
            if "memories.approved IS true" in sql:
                rows = [item for item in rows if item.approved is True]
            elif "memories.approved IS false" in sql:
                rows = [item for item in rows if item.approved is False]
            rows.sort(key=lambda item: item.id, reverse=True)
            return rows[:limit] if limit is not None else rows
        return []

    async def scalar(self, query):
        compiled = query.compile()
        sql = str(compiled)
        params = compiled.params
        desc = query.column_descriptions[0]
        entity = desc["entity"]
        col_name = desc.get("name")
        if entity is db.ProjectMember and col_name == "project_id":
            uid = self._member_user_param(params)
            pid = params.get("project_id_1")
            if uid is not None and pid is not None:
                return pid if (pid, uid) in self.project_members else None
            return None
        if entity is db.Project:
            pid = params.get("id_1")
            project = self.projects.get(pid) if isinstance(pid, UUID) else None
            if project is None:
                return None
            if "project_members" in sql:
                uid = self._member_user_param(params)
                if uid is not None and (project.id, uid) not in self.project_members:
                    return None
            return project
        if entity is db.Session:
            session = self.sessions.get(params.get("id_1"))
            if session is None:
                return None
            if "sessions.deleting IS false" in sql and session.deleting:
                return None
            if "project_members" in sql:
                uid = self._member_user_param(params)
                if uid is not None and (session.project_id, uid) not in self.project_members:
                    return None
            if col_name == "project_id":
                return session.project_id
            if col_name == "id":
                return session.id
            return session
        if entity is db.Run:
            return self.active_by_session.get(params.get("session_id_1", self.session_id))
        if entity is db.File:
            session_id = params.get("session_id_1", self.session_id)
            file = self.files.get((session_id, params["path_1"]))
            if file and "project_members" in sql:
                session = self.sessions.get(session_id)
                uid = self._member_user_param(params)
                if session is None or (
                    uid is not None and (session.project_id, uid) not in self.project_members
                ):
                    return None
            if file and col_name == "id":
                return file.id
            return file
        return None

    def add(self, record):
        now = datetime.now(UTC)
        if isinstance(record, db.StoredObject):
            return  # Only its file is ever looked up.
        if isinstance(record, db.ProjectMember):
            self.project_members.add((record.project_id, record.user_id))
            return
        if record.id is None:
            record.id = uuid4()
        if record.created_at is None:
            record.created_at = now
        if isinstance(record, db.Project):
            if record.revision is None:
                record.revision = 0
            if record.instructions is None:
                record.instructions = ""
            if record.default_pins is None:
                record.default_pins = []
            if record.policy_version is None:
                record.policy_version = 0
            self.projects[record.id] = record
        elif isinstance(record, db.Session):
            if record.deleting is None:
                record.deleting = False
            if record.updated_at is None:
                record.updated_at = now
            self.sessions[record.id] = record
        elif isinstance(record, db.Memory):
            if record.approved is None:
                record.approved = False
            self.memories[record.id] = record

    async def get_session(self, _sessionmaker, session_id, *, user_id=None):
        async with self() as connection:
            session = await connection.get(db.Session, session_id)
            if session is None or session.deleting:
                raise db.SessionNotFoundError(session_id)
            if user_id is not None and (session.project_id, user_id) not in self.project_members:
                raise db.SessionNotFoundError(session_id)
            return session

    async def bind_sandbox(
        self,
        _sessionmaker,
        session_id,
        sandbox_id,
        *,
        expected=None,
        owner_run_id=None,
        allocation_name=None,
    ):
        async with self():
            session = self.sessions.get(session_id)
            if session is None:
                raise db.SessionNotFoundError(session_id)
            if owner_run_id is not None and self.active_by_session.get(session_id) != owner_run_id:
                raise db.TurnConflictError
            if session.daytona_sandbox_id == expected:
                if allocation_name is not None:
                    if session.pending_sandbox_name != allocation_name:
                        return session.daytona_sandbox_id, False
                    session.pending_sandbox_name = None
                session.daytona_sandbox_id = sandbox_id
                session.sandbox_needs_cleanup = False
                session.updated_at = datetime.now(UTC)
                return sandbox_id, True
            return session.daytona_sandbox_id, False

    async def unlink_foreign_sandbox(self, _sessionmaker, session_id, run_id, *, sandbox_user_id):
        async with self():
            session = self.sessions[session_id]
            assert self.active_by_session[session_id] == run_id
            assert session.sandbox_user_id != sandbox_user_id
            return db.accounts.unlink_sandbox(session)

    async def reserve_sandbox(
        self, _sessionmaker, session_id, run_id, *, expected, sandbox_user_id
    ):
        async with self():
            session = self.sessions[session_id]
            if expected or session.pending_sandbox_name:
                assert session.sandbox_user_id == sandbox_user_id
            session.sandbox_user_id = sandbox_user_id
            assert session.daytona_sandbox_id == expected
            assert self.active_by_session[session_id] == run_id
            if session.pending_sandbox_name is not None:
                return session.pending_sandbox_name, True
            session.pending_sandbox_name = f"fleet-{run_id.hex}"
            return session.pending_sandbox_name, False

    async def start_run(
        self,
        _sessionmaker,
        session_id,
        _prompt,
        admit=None,
        *,
        user_id=None,
        max_concurrent_turns_per_user=0,
        models=None,
        daytona_key=None,
    ):
        async with self():
            session = self.sessions.get(session_id)
            if session is None:
                raise db.SessionNotFoundError(session_id)
            if user_id is not None and (session.project_id, user_id) not in self.project_members:
                raise db.SessionNotFoundError(session_id)
            if session_id in self.active_by_session:
                raise db.TurnConflictError
            if max_concurrent_turns_per_user > 0 and user_id is not None:
                active = sum(
                    1
                    for sid in self.active_by_session
                    if (self.sessions[sid].project_id, user_id) in self.project_members
                )
                if active >= max_concurrent_turns_per_user:
                    raise db.QuotaExceededError(
                        429, "Too many concurrent turns active", retry_after=5
                    )
            project = self.projects[session.project_id]
            policy = policy_snapshot(project)
            if admit is not None:
                admit(policy)
            run_id = uuid4()
            self.active_by_session[session_id] = run_id
            return SimpleNamespace(
                id=run_id,
                project_revision=project.revision,
                settings_snapshot={**self.workspace_overrides, **models} if models else None,
                project_policy=policy,
            )

    async def finish(self, _sessionmaker, run_id, *, status, **details):
        async with self():
            for session_id, active_id in list(self.active_by_session.items()):
                if active_id == run_id:
                    self.active_by_session.pop(session_id, None)
                    session = self.sessions[session_id]
                    if (
                        details.get("retire_sandbox_id") == session.daytona_sandbox_id
                        and session.daytona_sandbox_id is not None
                    ):
                        session.sandbox_needs_cleanup = True
                    if status == "completed":
                        await self.publish_files(self, session_id, details["files"])
                        self.ui_messages_by_session.setdefault(session_id, []).append(
                            {"id": str(run_id), "role": "assistant", "parts": details["ui_parts"]}
                        )
                    break
            return True

    async def publish_files(self, _db, session_id, files, *, run_id=None):
        paths = [path for owner, path in self.files if owner == session_id]
        for path in db.replaced_file_paths(paths, (file.path for file in files)):
            del self.files[(session_id, path)]
        return [self.publish_file(session_id, file) for file in files]

    def publish_file(self, session_id, file):
        record = self.files.setdefault(
            (session_id, file.path),
            db.File(
                id=uuid4(), session_id=session_id, path=file.path, created_at=datetime.now(UTC)
            ),
        )
        record.kind, record.object, record.object_key = file.kind, file.object, file.object.key
        return record

    async def publish_turn_inputs(self, _db, session_id, _run_id, files):
        await self.publish_files(self, session_id, files)

    async def list_files(self, _db, session_id):
        return sorted(
            (item for (sid, _), item in self.files.items() if sid == session_id),
            key=lambda item: item.path,
        )

    async def ui_messages(self, _sessionmaker, session_id, *, limit, before):
        async with self():
            return list(self.ui_messages_by_session.get(session_id, [])), None

    async def get_workspace_overrides(self, _sessionmaker):
        async with self():
            return dict(llm.settings_object(self.workspace_overrides))

    async def update_workspace_overrides(self, _sessionmaker, changes):
        async with self():
            merged = dict(llm.settings_object(self.workspace_overrides)) | changes
            updated = {key: value for key, value in merged.items() if value is not None}
            validated = llm.sanitize_overrides(updated)
            self.workspace_overrides = updated
            return validated

    async def reset_workspace_overrides(self, _sessionmaker):
        async with self():
            self.workspace_overrides = {}
            return {}


class OfflineStorage:
    def __init__(self, _settings):
        self.objects = {}
        self.checkouts = lambda: 0

    def close(self):
        pass

    def seed(self, store, path, content, *, kind="artifact"):
        stored = stored_object(content)
        self.objects[stored.key] = content
        return store.publish_file(store.session_id, db.StagedFile(path, kind, stored))

    async def put(self, key, path, *, sha256, size):
        assert self.checkouts() == 0
        self.objects[key] = path.read_bytes()
        self._check(key, sha256, size)

    async def download(self, key, path, *, sha256, size):
        assert self.checkouts() == 0
        if key not in self.objects:
            raise StorageObjectMissing("Fixture object missing")
        self._check(key, sha256, size)
        path.write_bytes(self.objects[key])

    def _check(self, key, sha256, size):
        body = self.objects[key]
        if len(body) != size or hashlib.sha256(body).hexdigest() != sha256:
            raise StorageIntegrityError("Fixture object changed")

    async def delete(self, keys):
        for key in keys:
            self.objects.pop(key, None)


async def call(factory, operation, *args, **options):
    async with factory.begin() as connection:
        return await operation(connection, *args, **options)


def stored_object(content, **values):
    return StoredObject(
        key=f"objects/{uuid4()}",
        sha256=hashlib.sha256(content).hexdigest(),
        size_bytes=len(content),
        **values,
    )


async def stage(factory, path, content, *, kind="artifact", storage=None):
    """Store an object, ready to become a thread's file."""
    stored = stored_object(content)
    async with factory.begin() as connection:
        connection.add(stored)
    if storage is not None:
        storage.objects[stored.key] = content
    return StagedFile(path, kind, stored)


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
