"""An in-memory database and object store behind the chat API."""

import hashlib
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

from fleet_rlm import (
    db,
)
from fleet_rlm.storage import ObjectStorage, StorageIntegrityError, StorageObjectMissing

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
        self.session_id = uuid4()
        self.session = db.Session(
            id=self.session_id,
            title="Test session",
            history_json={"messages": []},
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
        self.cleanup: dict[str, db.ObjectCleanup] = {}
        self.memories: dict[UUID, db.Memory] = {}
        self.ui_messages_by_session: dict[UUID, list[dict]] = {}
        self.statements = []
        self.workspace_overrides = {}
        self.installed_skills: dict[str, db.InstalledSkill] = {}

    @property
    def active(self) -> UUID | None:
        return self.active_by_session.get(self.session_id)

    @active.setter
    def active(self, value: UUID | None) -> None:
        if value is None:
            self.active_by_session.pop(self.session_id, None)
        else:
            self.active_by_session[self.session_id] = value

    async def list_installed_skills(self, _db):
        return [self.installed_skills[name] for name in sorted(self.installed_skills)]

    async def install_skill(self, _db, name, content):
        digest = hashlib.sha256(content).hexdigest()
        if (stored := self.installed_skills.get(name)) is not None:
            if stored.sha256 != digest:
                raise db.InstalledSkillConflictError(f"Skill '{name}' already exists")
            return False
        self.installed_skills[name] = db.InstalledSkill(
            name=name, markdown=content.decode(), sha256=digest
        )
        return True

    @asynccontextmanager
    async def __call__(self):
        self.checkouts += 1
        try:
            yield self
        finally:
            self.checkouts -= 1

    @asynccontextmanager
    async def begin(self):
        yield

    async def get(self, model, identity, **_options):
        if model is db.Session:
            return self.sessions.get(identity)
        if model is db.Memory:
            return self.memories.get(identity)
        return None

    async def delete(self, record):
        if isinstance(record, db.Session):
            self.sessions.pop(record.id, None)
            self.active_by_session.pop(record.id, None)
            for key in [key for key in self.files if key[0] == record.id]:
                self.files.pop(key, None)
            for mid in [mid for mid, mem in self.memories.items() if mem.session_id == record.id]:
                self.memories.pop(mid, None)
            for key in [key for key, item in self.cleanup.items() if item.session_id == record.id]:
                self.cleanup.pop(key)
        elif isinstance(record, db.Memory):
            self.memories.pop(record.id, None)

    async def execute(self, query):
        assert self.checkouts > 0
        self.statements.append(query)
        return []

    async def rollback(self):
        pass

    async def scalars(self, query):
        compiled = query.compile()
        sql = str(compiled)
        params = compiled.params
        limit = query._limit_clause.value if query._limit_clause is not None else None
        entity = query.column_descriptions[0]["entity"]
        if entity is db.Session:
            rows = sorted(
                self.sessions.values(),
                key=lambda item: (item.updated_at, item.id),
                reverse=True,
            )
            return rows[:limit] if limit is not None else rows
        if entity is db.File:
            session_id = params.get("session_id_1", self.session_id)
            rows = sorted(
                (item for (sid, _), item in self.files.items() if sid == session_id),
                key=lambda item: item.path,
            )
            return rows[:limit] if limit is not None else rows
        if entity is db.Memory:
            rows = list(self.memories.values())
            if "id_1" in params:
                rows = [item for item in rows if item.id == params["id_1"]]
            if "session_id_1" in params:
                rows = [item for item in rows if item.session_id == params["session_id_1"]]
            if "memories.approved IS true" in sql:
                rows = [item for item in rows if item.approved is True]
            elif "memories.approved IS false" in sql:
                rows = [item for item in rows if item.approved is False]
            rows.sort(key=lambda item: item.id, reverse=True)
            return rows[:limit] if limit is not None else rows
        return []

    async def scalar(self, query):
        if getattr(query, "is_update", False):
            params = query.compile().params
            if query.table.name == "sessions":
                session = self.sessions.get(params.get("id_1"))
                if session is None or session.deleting:
                    return None
                if "title" in params:
                    session.title = params["title"]
                if "model_override" in params:
                    if session.model_override != params["model_override"]:
                        session.reasoning_override = None
                    session.model_override = params["model_override"]
                if "reasoning_override" in params:
                    session.reasoning_override = params["reasoning_override"]
                session.updated_at = datetime.now(UTC)
                return session
            if query.table.name == "memories":
                memory = self.memories.get(params.get("id_1"))
                if memory is None:
                    return None
                if "content" in params:
                    memory.content = params["content"]
                if "approved" in params:
                    memory.approved = params["approved"]
                return memory
            return None
        entity = query.column_descriptions[0]["entity"]
        params = query.compile().params
        if entity is db.Session:
            session = self.sessions.get(params["id_1"])
            return session.project_id if session else None
        if entity is db.Run:
            return self.active_by_session.get(params.get("session_id_1", self.session_id))
        session_id = params.get("session_id_1", self.session_id)
        file = self.files.get((session_id, params["path_1"]))
        if file and query.column_descriptions[0]["name"] == "id":
            return file.id
        return file

    def add(self, record):
        now = datetime.now(UTC)
        if record.id is None:
            record.id = uuid4()
        if record.created_at is None:
            record.created_at = now
        if isinstance(record, db.Session):
            if record.deleting is None:
                record.deleting = False
            if record.history_json is None:
                record.history_json = {"messages": []}
            if record.updated_at is None:
                record.updated_at = now
            self.sessions[record.id] = record
        elif isinstance(record, db.File):
            if record.session_id is None:
                record.session_id = self.session_id
            if record.sha256 is None:
                record.sha256 = "0" * 64
            if record.size_bytes is None:
                record.size_bytes = 0
            if record.kind is None:
                record.kind = "artifact"
            self.files[(record.session_id, record.path)] = record
        elif isinstance(record, db.Memory):
            if record.approved is None:
                record.approved = False
            self.memories[record.id] = record

    async def get_session(self, _sessionmaker, session_id):
        async with self() as connection:
            session = await connection.get(db.Session, session_id)
            if session is None or session.deleting:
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

    async def reserve_sandbox(self, _sessionmaker, session_id, run_id, *, expected):
        async with self():
            session = self.sessions[session_id]
            assert session.daytona_sandbox_id == expected
            assert self.active_by_session[session_id] == run_id
            if session.pending_sandbox_name is not None:
                return session.pending_sandbox_name, True
            session.pending_sandbox_name = f"fleet-{run_id.hex}"
            return session.pending_sandbox_name, False

    async def acquire_root(self, _sessionmaker, session_id, _prompt, admit=None):
        async with self():
            if session_id not in self.sessions:
                raise db.SessionNotFoundError(session_id)
            if session_id in self.active_by_session or db.upload_is_active(
                self.sessions[session_id]
            ):
                raise db.TurnConflictError
            if admit is not None:
                admit(None)
            run_id = uuid4()
            self.active_by_session[session_id] = run_id
            return SimpleNamespace(
                id=run_id, project_revision=None, settings_snapshot=None, project_policy=None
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
                        assert "history_json" not in details
                        paths = [path for owner, path in self.files if owner == session_id]
                        for path in db.replaced_file_paths(
                            paths, (file["path"] for file in details["files"])
                        ):
                            self.discard_file(self.files.pop((session_id, path)))
                        for artifact in details["files"]:
                            self.upsert_file_values(session_id, **artifact)
                    break
            return True

    async def upsert_file(self, _sessionmaker, session_id, *, expected_upload=None, **values):
        async with self():
            session = self.sessions.get(session_id)
            if session is None or session.deleting or session.upload_key != expected_upload:
                raise db.SessionNotFoundError(session_id)
            session.upload_key = session.upload_started_at = None
            return self.upsert_file_values(session_id, **values)

    def upsert_file_values(self, session_id, *, path, **values):
        existing = self.files.get((session_id, path))
        if existing is None:
            existing = db.File(
                id=uuid4(),
                session_id=session_id,
                path=path,
                created_at=datetime.now(UTC),
            )
            self.files[(session_id, path)] = existing
        elif existing.object_key != values.get("object_key"):
            self.discard_file(existing)
        for name, value in values.items():
            setattr(existing, name, value)
        self.cleanup.pop(existing.object_key, None)
        return existing

    def discard_file(self, file):
        self.cleanup[file.object_key] = db.ObjectCleanup(
            session_id=file.session_id, object_key=file.object_key
        )

    async def register_object(self, _sessionmaker, session_id, key, upload_id, *, run_id=None):
        session = self.sessions.get(session_id)
        if session is None or session.deleting or (run_id is None and session.upload_key != key):
            raise db.SessionNotFoundError(session_id)
        if run_id is not None and self.active_by_session.get(session_id) != run_id:
            raise db.TurnConflictError
        self.cleanup[key] = db.ObjectCleanup(
            session_id=session_id, object_key=key, upload_id=upload_id, run_id=run_id
        )

    async def discarded_objects(self, _sessionmaker, session_id):
        session = self.sessions.get(session_id)
        active = self.active_by_session.get(session_id)
        return [
            item
            for item in self.cleanup.values()
            if item.session_id == session_id
            and session
            and (
                item.run_id != active
                if item.run_id is not None
                else item.object_key != session.upload_key
            )
        ]

    async def forget_objects(self, _sessionmaker, keys):
        for key in keys:
            self.cleanup.pop(key, None)

    async def release_upload(self, _sessionmaker, session_id, key):
        if (session := self.sessions.get(session_id)) and session.upload_key == key:
            session.upload_key = session.upload_started_at = None

    async def list_files(self, _sessionmaker, session_id):
        async with self():
            return sorted(
                (item for (sid, _), item in self.files.items() if sid == session_id),
                key=lambda item: item.path,
            )

    async def ui_messages(self, _sessionmaker, session_id, *, limit, before):
        async with self():
            return list(self.ui_messages_by_session.get(session_id, [])), None

    async def get_workspace_overrides(self, _sessionmaker):
        async with self():
            return dict(self.workspace_overrides)

    async def update_workspace_overrides(self, _sessionmaker, changes):
        async with self():
            for key, value in changes.items():
                if value is None:
                    self.workspace_overrides.pop(key, None)
                else:
                    self.workspace_overrides[key] = value
            return dict(self.workspace_overrides)

    async def reset_workspace_overrides(self, _sessionmaker):
        async with self():
            self.workspace_overrides.clear()
            return {}


class OfflineStorage:
    prefix = staticmethod(ObjectStorage.prefix)
    new_key = ObjectStorage.new_key

    def __init__(self, _settings):
        self.objects = {}
        self.checkouts = lambda: 0

    def close(self):
        pass

    def seed(self, store, path, content, *, kind="artifact"):
        key = self.new_key(store.session_id)
        self.objects[key] = content
        return store.upsert_file_values(
            store.session_id,
            path=path,
            kind=kind,
            object_key=key,
            sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
        )

    async def put(self, key, path, *, register):
        assert self.checkouts() == 0
        await register("fixture-upload")
        body = path.read_bytes()
        self.objects[key] = body
        return hashlib.sha256(body).hexdigest(), len(body)

    async def download(self, key, path, *, sha256, size):
        assert self.checkouts() == 0
        if key not in self.objects:
            raise StorageObjectMissing("Fixture object missing")
        body = self.objects[key]
        if len(body) != size or hashlib.sha256(body).hexdigest() != sha256:
            raise StorageIntegrityError("Fixture object changed")
        path.write_bytes(body)

    async def reclaim(self, key, _upload_id):
        assert self.checkouts() == 0
        self.objects.pop(key, None)

    async def delete_session(self, session_id):
        assert self.checkouts() == 0
        prefix = self.prefix(session_id)
        for key in list(self.objects):
            if key.startswith(prefix):
                del self.objects[key]
