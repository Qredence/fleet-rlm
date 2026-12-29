"""Postgres tables, type aliases and repository errors."""

from datetime import datetime
from typing import Any, ClassVar, Literal, NamedTuple
from uuid import UUID

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    Float,
    ForeignKey,
    Index,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, declared_attr, mapped_column, relationship

from ..config import ProviderApiMode, ProviderCredentialSource, ProviderDialect

RUNNING_INDEX = "uq_runs_one_running"
INLINE_DOCUMENT_PREFIX = "files/inline-message-"
INLINE_DOCUMENT_MIN_CHARS = 16_384
LLM_PROVIDER_NAME_CONSTRAINT = "uq_llm_providers_name"
OPTIMIZATION_LOCK_INDEX = "optimization_runs_one_running"
_USER_ID_CHECK = "~ '^neon:[A-Za-z0-9._:@-]{1,128}$'"


# Mutations lock the Session before its Run. New rows that point at the Session can still commit.
SESSION_WRITE_LOCK: dict[str, Any] = {"key_share": True}

type SessionFactory = async_sessionmaker[AsyncSession]
type JsonObject = dict[str, Any]
type TerminalStatus = Literal["completed", "failed", "cancelled"]
type RunStatus = Literal["running", "completed", "failed", "cancelled"]
type FileKind = Literal["input", "artifact"]
type ProjectFileSource = Literal["input", "artifact", "answer", "edit"]
type MemoryScope = Literal["session", "project", "global"]
type MemoryKind = Literal["fact", "procedure"]
type ProgramName = Literal["agent", "skills", "memory"]
type OptimizationKind = Literal["evaluate", "optimize"]
type ProjectMemberRole = Literal["owner"]
type ImageStatus = Literal["building", "ready", "failed"]


class Base(DeclarativeBase):
    # A Literal column also needs mapped_column(Text). Without it SQLAlchemy creates an enum.
    type_annotation_map: ClassVar[dict] = {
        str: Text,
        float: Float,
        datetime: DateTime(timezone=True),
    }


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (
        CheckConstraint("revision >= 0"),
        CheckConstraint("octet_length(instructions) <= 2048"),
        CheckConstraint("policy_version >= 0"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("uuidv7()"))
    name: Mapped[str]
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    archived_at: Mapped[datetime | None]
    instructions: Mapped[str] = mapped_column(server_default=text("''"))
    # None inherits every available skill, including later installs. [] disables skills.
    skill_allowlist: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True))
    default_pins: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    policy_version: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))


class ProjectMember(Base):
    __tablename__ = "project_members"
    __table_args__ = (
        CheckConstraint(
            "user_id ~ '^(fleet:workspace|neon:[A-Za-z0-9._:@-]{1,128})$'",
            name="ck_project_members_user_id",
        ),
        CheckConstraint("role IN ('owner')", name="ck_project_members_role"),
        Index("idx_project_members_user_project", "user_id", "project_id"),
    )

    project_id: Mapped[UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[str] = mapped_column(primary_key=True)
    role: Mapped[ProjectMemberRole] = mapped_column(
        Text, default="owner", server_default=text("'owner'")
    )
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class StoredObject(Base):
    """One object in storage. It is written once and deleted when nothing points at it."""

    __tablename__ = "objects"
    __table_args__ = (
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_objects_sha256"),
        CheckConstraint("size_bytes >= 0", name="ck_objects_size_bytes"),
    )

    key: Mapped[str] = mapped_column(primary_key=True)
    sha256: Mapped[str] = mapped_column(CHAR(64))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    # The start of a text file that a project may share, for project search.
    search_text: Mapped[str | None] = mapped_column(deferred=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class _HasObject:
    """A file that points at a stored object."""

    object_key: Mapped[str] = mapped_column(ForeignKey("objects.key"), index=True)

    @declared_attr
    def object(cls) -> Mapped[StoredObject]:
        return relationship(lazy="joined", innerjoin=True)

    @property
    def sha256(self) -> str:
        return self.object.sha256

    @property
    def size_bytes(self) -> int:
        return self.object.size_bytes


class ProjectFile(_HasObject, Base):
    """One version of a project's file. Versions are never changed or deleted."""

    __tablename__ = "project_files"
    __table_args__ = (
        UniqueConstraint("project_id", "revision"),
        CheckConstraint("revision > 0", name="ck_project_files_revision"),
        CheckConstraint(
            "source_kind IN ('input', 'artifact', 'answer', 'edit')",
            name="ck_project_files_source_kind",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("uuidv7()"))
    project_id: Mapped[UUID] = mapped_column(ForeignKey("projects.id", ondelete="RESTRICT"))
    path: Mapped[str]
    revision: Mapped[int] = mapped_column(BigInteger)
    source_kind: Mapped[ProjectFileSource] = mapped_column(Text)
    # Where it came from. These stay after the thread is deleted.
    source_session_id: Mapped[UUID | None]
    source_file_id: Mapped[UUID | None]
    source_run_id: Mapped[UUID | None]
    dependency_ids: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


Index("idx_project_heads", ProjectFile.project_id, ProjectFile.path, ProjectFile.revision.desc())


class Session(Base):
    __tablename__ = "sessions"
    __table_args__ = (
        CheckConstraint(f"sandbox_user_id {_USER_ID_CHECK}", name="ck_sessions_sandbox_user_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("uuidv7()"))
    project_id: Mapped[UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="RESTRICT"), index=True
    )
    title: Mapped[str]
    daytona_sandbox_id: Mapped[str | None] = mapped_column(Text, unique=True)
    pending_sandbox_name: Mapped[str | None]
    # Whose Daytona account holds the sandbox. Null means the server's.
    sandbox_user_id: Mapped[str | None]
    sandbox_needs_cleanup: Mapped[bool] = mapped_column(server_default=text("false"))
    deleting: Mapped[bool] = mapped_column(server_default=text("false"))
    model_override: Mapped[str | None]
    reasoning_override: Mapped[JsonObject | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class Run(Base):
    """One turn. Its transcript holds the work of its sub-agents."""

    __tablename__ = "runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'completed', 'failed', 'cancelled')", name="ck_runs_status"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("uuidv7()"))
    session_id: Mapped[UUID] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"))
    prompt: Mapped[str]
    answer: Mapped[str | None]
    ui_parts: Mapped[list[JsonObject]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    status: Mapped[RunStatus] = mapped_column(Text, server_default=text("'running'"))
    error: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    finished_at: Mapped[datetime | None]
    # The turn's frozen view of the project catalog and the verified versions it staged.
    project_revision: Mapped[int] = mapped_column(
        BigInteger, CheckConstraint("project_revision >= 0", name="ck_runs_project_revision")
    )
    project_inputs: Mapped[list[JsonObject] | None] = mapped_column(JSONB(none_as_null=True))
    # Nonsecret workspace overrides frozen at admission. Null on legacy rows.
    settings_snapshot: Mapped[JsonObject | None] = mapped_column(JSONB(none_as_null=True))
    project_policy: Mapped[JsonObject] = mapped_column(JSONB)


Index(RUNNING_INDEX, Run.session_id, unique=True, postgresql_where=Run.status == "running")
Index("idx_runs_session", Run.session_id, Run.id.desc())


class File(_HasObject, Base):
    __tablename__ = "files"
    __table_args__ = (
        UniqueConstraint("session_id", "path", name="uq_files_session_path"),
        CheckConstraint("kind IN ('input', 'artifact')", name="ck_files_kind"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("uuidv7()"))
    session_id: Mapped[UUID] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"))
    path: Mapped[str]
    kind: Mapped[FileKind] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    origin_run_id: Mapped[UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"))


class StagedFile(NamedTuple):
    """A stored object that is about to become a thread's file."""

    path: str
    kind: FileKind
    object: StoredObject


class Memory(Base):
    """A fact or a procedure that one thread, one project or every thread can recall."""

    __tablename__ = "memories"
    __table_args__ = (
        CheckConstraint("kind IN ('fact', 'procedure')", name="ck_memories_kind"),
        CheckConstraint("scope IN ('session', 'project', 'global')", name="ck_memories_scope"),
        CheckConstraint(
            "(scope = 'session') = (session_id IS NOT NULL)"
            " AND (scope = 'project') = (project_id IS NOT NULL)",
            name="ck_memories_owner",
        ),
        CheckConstraint(
            "kind <> 'fact' OR scope IN ('project', 'global')",
            name="ck_memories_fact_scope",
        ),
        UniqueConstraint("origin_run_id", name="uq_memories_origin_run_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("uuidv7()"))
    kind: Mapped[MemoryKind] = mapped_column(Text)
    scope: Mapped[MemoryScope] = mapped_column(Text)
    # The owner. Deleting it deletes the memory.
    session_id: Mapped[UUID | None] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"))
    project_id: Mapped[UUID | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    # Where it came from. Deleting that thread keeps a shared memory.
    origin_session_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("sessions.id", ondelete="SET NULL", deferrable=True, initially="DEFERRED"),
        index=True,
    )
    origin_project_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("projects.id", ondelete="SET NULL"), index=True
    )
    origin_run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("runs.id", ondelete="SET NULL", deferrable=True, initially="DEFERRED")
    )
    skill_name: Mapped[str | None]
    suggested_scope: Mapped[MemoryScope | None] = mapped_column(Text)
    content: Mapped[str]
    approved: Mapped[bool] = mapped_column(server_default=text("false"))
    search_tsv: Mapped[str] = mapped_column(
        TSVECTOR, Computed("to_tsvector('english', content)", persisted=True)
    )
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


Index(
    "idx_files_origin_run_id",
    File.origin_run_id,
    postgresql_where=File.origin_run_id.is_not(None),
)


Index("idx_memories_search_tsv", Memory.search_tsv, postgresql_using="gin")
Index("idx_memories_session_id", Memory.session_id)
Index("idx_memories_project", Memory.project_id)


class WorkspaceSettings(Base):
    __tablename__ = "workspace_settings"
    __table_args__ = (CheckConstraint("id = 1", name="ck_workspace_settings_singleton"),)

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=1)
    overrides: Mapped[JsonObject] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class Skill(Base):
    """An installed SKILL.md, for one project or for all of them. It is written once per name."""

    __tablename__ = "skills"
    __table_args__ = (
        CheckConstraint("octet_length(markdown) BETWEEN 1 AND 65536", name="ck_skills_size"),
        UniqueConstraint(
            "project_id", "name", name="uq_skills_name", postgresql_nulls_not_distinct=True
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("uuidv7()"))
    project_id: Mapped[UUID | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    name: Mapped[str]
    markdown: Mapped[str]


class LLMProvider(Base):
    __tablename__ = "llm_providers"
    __table_args__ = (
        CheckConstraint("length(btrim(name)) > 0", name="ck_llm_providers_name_nonempty"),
        CheckConstraint(
            "dialect IN ('openai', 'openai_compatible', 'anthropic', 'gemini', "
            "'openrouter', 'xai', 'groq', 'deepseek', 'ollama', 'vllm', 'typesafe', "
            "'neon_ai_gateway')",
            name="ck_llm_providers_dialect",
        ),
        CheckConstraint(
            "credential_source IN ('explicit', 'branch_env')",
            name="ck_llm_providers_credential_source",
        ),
        CheckConstraint(
            "credential_source <> 'branch_env' OR ("
            "dialect = 'neon_ai_gateway' "
            "AND base_url IS NULL "
            "AND api_key_ciphertext IS NULL "
            "AND api_key_hint IS NULL"
            ")",
            name="ck_llm_providers_branch_env_shape",
        ),
        CheckConstraint(
            "dialect <> 'neon_ai_gateway' OR credential_source <> 'explicit' OR ("
            "NULLIF(btrim(base_url), '') IS NOT NULL AND "
            "NULLIF(btrim(api_key_ciphertext), '') IS NOT NULL)",
            name="ck_llm_providers_explicit_gateway",
        ),
        CheckConstraint(
            "api_mode IN ('auto', 'chat', 'responses')",
            name="ck_llm_providers_api_mode",
        ),
        CheckConstraint(f"owner_user_id {_USER_ID_CHECK}", name="ck_llm_providers_owner"),
        CheckConstraint(
            "owner_user_id IS NULL OR ("
            "credential_source = 'explicit' AND base_url IS NULL "
            "AND NULLIF(btrim(api_key_ciphertext), '') IS NOT NULL "
            "AND dialect IN ('openai', 'anthropic', 'gemini', 'openrouter', 'xai', 'groq', "
            "'deepseek', 'typesafe'))",
            name="ck_llm_providers_user_shape",
        ),
        UniqueConstraint(
            "owner_user_id",
            "name",
            name=LLM_PROVIDER_NAME_CONSTRAINT,
            postgresql_nulls_not_distinct=True,
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("uuidv7()"))
    # The user whose key it holds. Null means the server's.
    owner_user_id: Mapped[str | None]
    name: Mapped[str]
    dialect: Mapped[ProviderDialect] = mapped_column(Text)
    credential_source: Mapped[ProviderCredentialSource] = mapped_column(
        Text, default="explicit", server_default=text("'explicit'")
    )
    api_mode: Mapped[ProviderApiMode] = mapped_column(Text, server_default=text("'auto'"))
    base_url: Mapped[str | None]
    api_key_ciphertext: Mapped[str | None]
    api_key_hint: Mapped[str | None]
    default_model: Mapped[str | None]
    cached_models_json: Mapped[list[JsonObject] | None] = mapped_column(JSONB)
    last_tested_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class UserAccount(Base):
    """The keys a user brings, and the models they chose. Admins use the server's instead."""

    __tablename__ = "user_accounts"
    __table_args__ = (
        CheckConstraint(f"user_id {_USER_ID_CHECK}", name="ck_user_accounts_user_id"),
        CheckConstraint(
            "(tavily_key_ciphertext IS NULL) = (tavily_key_hint IS NULL)",
            name="ck_user_accounts_tavily_key",
        ),
        CheckConstraint(
            "num_nulls(daytona_key_ciphertext, daytona_key_hint, daytona_project_id) IN (0, 3)",
            name="ck_user_accounts_daytona_key",
        ),
        CheckConstraint(
            "image_status IN ('building', 'ready', 'failed')",
            name="ck_user_accounts_image_status",
        ),
        CheckConstraint(
            "num_nulls(image_id, image_name, image_status) = 3 "
            "OR (image_name IS NOT NULL AND image_status IS NOT NULL "
            "AND daytona_key_ciphertext IS NOT NULL "
            "AND (image_status = 'failed' OR image_id IS NOT NULL))",
            name="ck_user_accounts_image",
        ),
    )

    user_id: Mapped[str] = mapped_column(primary_key=True)
    models: Mapped[JsonObject] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    tavily_key_ciphertext: Mapped[str | None]
    tavily_key_hint: Mapped[str | None]
    daytona_key_ciphertext: Mapped[str | None]
    daytona_key_hint: Mapped[str | None]
    # The Daytona project the key belongs to. A new key for the same one keeps its sandboxes.
    daytona_project_id: Mapped[str | None]
    image_id: Mapped[str | None]
    image_name: Mapped[str | None]
    image_status: Mapped[ImageStatus | None] = mapped_column(Text)
    image_error: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class Dataset(Base):
    """An uploaded dataset. Fleet's own datasets are files."""

    __tablename__ = "datasets"
    __table_args__ = (
        CheckConstraint("program IN ('agent', 'skills', 'memory')"),
        UniqueConstraint("program", "name"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("uuidv7()"))
    program: Mapped[ProgramName] = mapped_column(Text)
    name: Mapped[str]
    rows: Mapped[list[JsonObject]] = mapped_column(JSONB, deferred=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class OptimizationRun(Base):
    """One evaluation or optimization, and the version of the program it produced."""

    __tablename__ = "optimization_runs"
    __table_args__ = (
        CheckConstraint("program IN ('agent', 'skills', 'memory')"),
        CheckConstraint("kind IN ('evaluate', 'optimize')"),
        CheckConstraint("status IN ('running', 'completed', 'failed', 'cancelled')"),
        CheckConstraint("NOT active OR (status = 'completed' AND state IS NOT NULL)"),
        Index(
            OPTIMIZATION_LOCK_INDEX,
            "status",
            unique=True,
            postgresql_where=text("status = 'running'"),
        ),
        Index(
            "optimization_runs_one_active", "program", unique=True, postgresql_where=text("active")
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("uuidv7()"))
    program: Mapped[ProgramName] = mapped_column(Text)
    kind: Mapped[OptimizationKind] = mapped_column(Text)
    dataset: Mapped[str]
    settings: Mapped[JsonObject] = mapped_column(JSONB)
    status: Mapped[RunStatus] = mapped_column(Text, server_default=text("'running'"))
    progress: Mapped[JsonObject] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    # How many cases were held out, and their average percent before and after.
    scores: Mapped[JsonObject] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    cases: Mapped[list[JsonObject]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb"), deferred_group="report"
    )
    changes: Mapped[list[JsonObject]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb"), deferred_group="report"
    )
    state: Mapped[JsonObject | None] = mapped_column(JSONB(none_as_null=True), deferred=True)
    active: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    error: Mapped[str | None]
    mlflow_run_id: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    heartbeat_at: Mapped[datetime] = mapped_column(server_default=func.now())
    finished_at: Mapped[datetime | None]


class SessionNotFoundError(LookupError):
    pass


class TurnConflictError(RuntimeError):
    pass


class SkillConflictError(RuntimeError):
    pass


class ProviderConflictError(RuntimeError):
    """A provider's name is taken, or something still uses the provider."""


class AccountConflictError(RuntimeError):
    """A user's keys are in use, or changed while something was starting."""


class OptimizationBusyError(RuntimeError):
    """Another optimization is running."""


class QuotaExceededError(RuntimeError):
    """A caller reached a per-user concurrency limit."""

    def __init__(self, status: int, detail: str, retry_after: int | None = None) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.retry_after = retry_after
