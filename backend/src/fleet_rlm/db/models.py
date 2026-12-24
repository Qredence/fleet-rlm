"""Postgres tables, type aliases and repository errors."""

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, Literal, TypedDict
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
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from ..config import ProviderApiMode, ProviderDialect
from ..opt_spec import OptimizationTarget

ROOT_LOCK_INDEX = "uq_runs_one_running_root_per_session"
INLINE_DOCUMENT_PREFIX = "files/inline-message-"
INLINE_DOCUMENT_MIN_CHARS = 16_384
_RUNNING_ROOT = text("parent_run_id IS NULL AND status = 'running'")
OPT_JOB_LOCK_INDEX = "uq_optimization_jobs_one_active_per_target"
_ACTIVE_OPT_JOB = text("status IN ('queued', 'running')")
OPT_PROMOTION_LOCK_INDEX = "uq_optimization_promotions_one_active_per_target"
_ACTIVE_OPT_PROMOTION = text("active = true")
LLM_PROVIDER_NAME_CONSTRAINT = "uq_llm_providers_name"
_OPT_DATASET_NAME_CONSTRAINT = "uq_optimization_datasets_name"
OPTIMIZATION_LOCK_INDEX = "optimization_runs_one_running"
UPLOAD_LEASE = timedelta(minutes=5)


# Mutations lock the Session before its root Run. Allow foreign-key checks by child inserts.
SESSION_WRITE_LOCK: dict[str, Any] = {"key_share": True}

type SessionFactory = async_sessionmaker[AsyncSession]
type JsonObject = dict[str, Any]
type TerminalStatus = Literal["completed", "failed", "cancelled"]
type RunStatus = Literal["running", "completed", "failed", "cancelled"]
type RunKind = Literal["root", "subagent", "llm_query"]
type FileKind = Literal["input", "artifact"]
type ProjectFileState = Literal["staging", "committed", "abandoned"]
type ProjectFileSource = Literal["input", "artifact", "answer", "edit"]
type MemoryScope = Literal["session", "project", "global"]
type MemoryKind = Literal["fact", "procedure"]
type ProgramName = Literal["agent", "skills", "memory"]
type OptimizationKind = Literal["evaluate", "optimize"]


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


class ProjectSkill(Base):
    __tablename__ = "project_skills"
    project_id: Mapped[UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    name: Mapped[str] = mapped_column(primary_key=True)
    markdown: Mapped[str]


class ProjectFile(Base):
    search_text: Mapped[str | None] = mapped_column(deferred=True)
    __tablename__ = "project_files"
    __table_args__ = (
        UniqueConstraint("project_id", "request_id"),
        UniqueConstraint("project_id", "revision"),
        CheckConstraint("size_bytes >= 0"),
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'"),
        CheckConstraint(
            "(state = 'committed' AND revision IS NOT NULL AND revision > 0) "
            "OR (state IN ('staging','abandoned') AND revision IS NULL)"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    project_id: Mapped[UUID] = mapped_column(ForeignKey("projects.id", ondelete="RESTRICT"))
    path: Mapped[str]
    request_id: Mapped[UUID]
    request_digest: Mapped[str] = mapped_column(CHAR(64))
    expected_file_id: Mapped[UUID | None]
    object_key: Mapped[str] = mapped_column(unique=True)
    sha256: Mapped[str] = mapped_column(CHAR(64))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    source_session_id: Mapped[UUID | None]
    source_file_id: Mapped[UUID | None]
    source_run_id: Mapped[UUID | None]
    source_version: Mapped[str | None]
    source_kind: Mapped[ProjectFileSource] = mapped_column(Text)
    dependency_ids: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True))
    state: Mapped[ProjectFileState] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    retry_at: Mapped[datetime]
    revision: Mapped[int | None] = mapped_column(BigInteger)


Index(
    "idx_project_heads",
    ProjectFile.project_id,
    ProjectFile.path,
    ProjectFile.revision.desc(),
    postgresql_where=ProjectFile.state == "committed",
)
Index(
    "idx_project_recovery", ProjectFile.retry_at, postgresql_where=ProjectFile.state != "committed"
)


class Session(Base):
    __tablename__ = "sessions"

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("uuidv7()"))
    project_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("projects.id", ondelete="RESTRICT"), index=True
    )
    title: Mapped[str]
    daytona_sandbox_id: Mapped[str | None] = mapped_column(Text, unique=True)
    pending_sandbox_name: Mapped[str | None]
    sandbox_needs_cleanup: Mapped[bool] = mapped_column(server_default=text("false"))
    deleting: Mapped[bool] = mapped_column(server_default=text("false"))
    upload_key: Mapped[str | None]
    upload_started_at: Mapped[datetime | None]
    history_json: Mapped[JsonObject] = mapped_column(
        JSONB, server_default=text("""'{"messages": []}'::jsonb"""), deferred=True
    )
    model_override: Mapped[str | None]
    reasoning_override: Mapped[JsonObject | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (
        CheckConstraint("depth BETWEEN 0 AND 8", name="ck_runs_depth"),
        CheckConstraint("kind IN ('root', 'subagent', 'llm_query')", name="ck_runs_kind"),
        CheckConstraint(
            "status IN ('running', 'completed', 'failed', 'cancelled')", name="ck_runs_status"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("uuidv7()"))
    session_id: Mapped[UUID] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"))
    parent_run_id: Mapped[UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    root_run_id: Mapped[UUID]
    depth: Mapped[int] = mapped_column(SmallInteger)
    kind: Mapped[RunKind] = mapped_column(Text)
    prompt: Mapped[str]
    answer: Mapped[str | None]
    ui_parts: Mapped[list[JsonObject]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    status: Mapped[RunStatus] = mapped_column(Text, server_default=text("'running'"))
    error: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    finished_at: Mapped[datetime | None]
    # A project root's frozen catalog view and the verified versions it staged.
    project_revision: Mapped[int | None] = mapped_column(
        BigInteger, CheckConstraint("project_revision IS NULL OR project_revision >= 0")
    )
    project_inputs: Mapped[list[JsonObject] | None] = mapped_column(JSONB(none_as_null=True))
    # Nonsecret workspace overrides frozen at admission. Null on legacy rows.
    settings_snapshot: Mapped[JsonObject | None] = mapped_column(JSONB(none_as_null=True))
    project_policy: Mapped[JsonObject | None] = mapped_column(JSONB(none_as_null=True))


Index(ROOT_LOCK_INDEX, Run.session_id, unique=True, postgresql_where=_RUNNING_ROOT)
Index("idx_runs_root_tree", Run.root_run_id, Run.id)
Index(
    "idx_runs_session_roots",
    Run.session_id,
    Run.id.desc(),
    postgresql_where=Run.parent_run_id.is_(None),
)
Index("idx_runs_session_id", Run.session_id)
Index(
    "idx_runs_parent_run_id",
    Run.parent_run_id,
    postgresql_where=Run.parent_run_id.is_not(None),
)


class File(Base):
    __tablename__ = "files"
    __table_args__ = (
        UniqueConstraint("session_id", "path", name="uq_files_session_path"),
        CheckConstraint("kind IN ('input', 'artifact')", name="ck_files_kind"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("uuidv7()"))
    session_id: Mapped[UUID] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"))
    path: Mapped[str]
    object_key: Mapped[str]
    sha256: Mapped[str] = mapped_column(CHAR(64))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[FileKind] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    origin_run_id: Mapped[UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"))

    @property
    def version(self) -> str:
        return hashlib.sha256(self.object_key.encode()).hexdigest()


class Deliverable(Base):
    """Immutable thread file snapshot. The run owns membership and input lineage."""

    __tablename__ = "deliverables"
    __table_args__ = (UniqueConstraint("run_id", "path"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("uuidv7()"))
    run_id: Mapped[UUID] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    file_id: Mapped[UUID]
    path: Mapped[str]
    object_key: Mapped[str] = mapped_column(unique=True)
    sha256: Mapped[str] = mapped_column(CHAR(64))
    size_bytes: Mapped[int] = mapped_column(BigInteger, CheckConstraint("size_bytes >= 0"))
    published_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("project_files.id", ondelete="SET NULL")
    )

    @property
    def version(self) -> str:
        return hashlib.sha256(self.object_key.encode()).hexdigest()


class StoredObject(TypedDict):
    object_key: str
    sha256: str
    size_bytes: int


class StagedFile(StoredObject):
    path: str
    kind: FileKind


class ObjectCleanup(Base):
    """An uncommitted multipart write or an object retired by a manifest change."""

    __tablename__ = "workspace_object_cleanup"

    object_key: Mapped[str] = mapped_column(Text, primary_key=True)
    session_id: Mapped[UUID] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), index=True
    )
    upload_id: Mapped[str | None]
    run_id: Mapped[UUID | None] = mapped_column()


class Memory(Base):
    project_id: Mapped[UUID | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    origin_session_id: Mapped[UUID | None]
    origin_run_id: Mapped[UUID | None]
    __tablename__ = "memories"
    __table_args__ = (
        UniqueConstraint("source_run_id", name="uq_memories_source_run_id"),
        CheckConstraint(
            "procedure_scope IS NULL OR procedure_scope IN ('session', 'project', 'global')",
            name="ck_memories_procedure_scope",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("uuidv7()"))
    session_id: Mapped[UUID | None] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"))
    source_run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("runs.id", name="fk_memories_source_run_id", ondelete="CASCADE")
    )
    skill_name: Mapped[str | None]
    procedure_scope: Mapped[MemoryScope | None] = mapped_column(Text)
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
    overrides_json: Mapped[JsonObject] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class InstalledSkill(Base):
    """Installed SKILL.md text shared by every worker. Rows are written once per name."""

    __tablename__ = "installed_skills"
    __table_args__ = (
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_installed_skills_sha256"),
        CheckConstraint(
            "octet_length(markdown) BETWEEN 1 AND 65536", name="ck_installed_skills_size"
        ),
    )

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    markdown: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


type OptimizationJobTarget = Literal["rlm", "skills", "memory", "skill_revision"]
type OptimizationDatasetSource = Literal["builtin", "custom", "db"]
type OptimizationJobStatus = Literal["queued", "running", "completed", "failed", "cancelled"]


class LLMProvider(Base):
    __tablename__ = "llm_providers"
    __table_args__ = (
        CheckConstraint("length(btrim(name)) > 0", name="ck_llm_providers_name_nonempty"),
        CheckConstraint(
            "dialect IN ('openai', 'openai_compatible', 'anthropic', 'gemini', "
            "'openrouter', 'xai', 'groq', 'deepseek', 'ollama', 'vllm', 'typesafe')",
            name="ck_llm_providers_dialect",
        ),
        CheckConstraint(
            "api_mode IN ('auto', 'chat', 'responses')",
            name="ck_llm_providers_api_mode",
        ),
        UniqueConstraint("name", name=LLM_PROVIDER_NAME_CONSTRAINT),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("uuidv7()"))
    name: Mapped[str]
    dialect: Mapped[ProviderDialect] = mapped_column(Text)
    api_mode: Mapped[ProviderApiMode] = mapped_column(Text, server_default=text("'auto'"))
    base_url: Mapped[str | None]
    api_key_ciphertext: Mapped[str | None]
    api_key_hint: Mapped[str | None]
    default_model: Mapped[str | None]
    cached_models_json: Mapped[list[JsonObject] | None] = mapped_column(JSONB)
    last_tested_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class OptimizationDataset(Base):
    __tablename__ = "optimization_datasets"
    __table_args__ = (
        CheckConstraint(
            "target IN ('rlm', 'skills', 'memory')", name="ck_optimization_datasets_target"
        ),
        UniqueConstraint("name", name=_OPT_DATASET_NAME_CONSTRAINT),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("uuidv7()"))
    name: Mapped[str]
    target: Mapped[OptimizationTarget] = mapped_column(Text)
    object_key: Mapped[str]
    sha256: Mapped[str] = mapped_column(CHAR(64))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    row_count: Mapped[int]
    summary_json: Mapped[JsonObject] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class OptimizationJob(Base):
    __tablename__ = "optimization_jobs"
    __table_args__ = (
        CheckConstraint(
            "target IN ('rlm', 'skills', 'memory', 'skill_revision')",
            name="ck_optimization_jobs_target",
        ),
        CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed', 'cancelled')",
            name="ck_optimization_jobs_status",
        ),
        CheckConstraint(
            "dataset_source IN ('builtin', 'custom', 'db')",
            name="ck_optimization_jobs_dataset_source",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("uuidv7()"))
    target: Mapped[OptimizationJobTarget] = mapped_column(Text)
    status: Mapped[OptimizationJobStatus] = mapped_column(Text, server_default=text("'queued'"))
    stage: Mapped[str] = mapped_column(Text, server_default=text("'queued'"))
    dataset_source: Mapped[OptimizationDatasetSource] = mapped_column(Text)
    dataset_name: Mapped[str | None]
    dataset_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("optimization_datasets.id", ondelete="SET NULL")
    )
    decision_provider_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "llm_providers.id",
            name="fk_optimization_jobs_decision_provider_id",
            ondelete="SET NULL",
        )
    )
    config_json: Mapped[JsonObject] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    progress_json: Mapped[JsonObject] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    report_json: Mapped[JsonObject | None] = mapped_column(JSONB)
    log_tail: Mapped[str] = mapped_column(Text, server_default=text("''"))
    saved: Mapped[bool | None]
    baseline_score: Mapped[float | None]
    optimized_score: Mapped[float | None]
    train_size: Mapped[int | None]
    val_size: Mapped[int | None]
    holdout_size: Mapped[int | None]
    artifact_object_key: Mapped[str | None]
    artifact_sha256: Mapped[str | None] = mapped_column(CHAR(64))
    artifact_size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    resolved_decision_model: Mapped[str | None]
    mlflow_run_id: Mapped[str | None]
    mlflow_experiment: Mapped[str | None]
    cancel_requested: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    error: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    started_at: Mapped[datetime | None]
    heartbeat_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]


ACTIVE_JOBS = OptimizationJob.status.in_(("queued", "running"))
Index(OPT_JOB_LOCK_INDEX, OptimizationJob.target, unique=True, postgresql_where=_ACTIVE_OPT_JOB)
Index("idx_optimization_jobs_created", OptimizationJob.created_at.desc(), OptimizationJob.id.desc())
Index(
    "idx_optimization_jobs_target_created",
    OptimizationJob.target,
    OptimizationJob.created_at.desc(),
    OptimizationJob.id.desc(),
)
Index(
    "idx_optimization_jobs_decision_provider_id",
    OptimizationJob.decision_provider_id,
    postgresql_where=OptimizationJob.decision_provider_id.is_not(None),
)


class OptimizationPromotion(Base):
    __tablename__ = "optimization_promotions"
    __table_args__ = (
        CheckConstraint(
            "target IN ('rlm', 'skills', 'memory')", name="ck_optimization_promotions_target"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("uuidv7()"))
    target: Mapped[OptimizationTarget] = mapped_column(Text)
    job_id: Mapped[UUID] = mapped_column(ForeignKey("optimization_jobs.id", ondelete="RESTRICT"))
    artifact_object_key: Mapped[str]
    artifact_sha256: Mapped[str] = mapped_column(CHAR(64))
    artifact_size_bytes: Mapped[int] = mapped_column(BigInteger)
    resolved_decision_model: Mapped[str | None]
    decision_provider_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "llm_providers.id",
            name="fk_optimization_promotions_decision_provider_id",
            ondelete="SET NULL",
        )
    )
    active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    promoted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    rolled_back_at: Mapped[datetime | None]


Index(
    OPT_PROMOTION_LOCK_INDEX,
    OptimizationPromotion.target,
    unique=True,
    postgresql_where=_ACTIVE_OPT_PROMOTION,
)
Index(
    "idx_optimization_promotions_target_promoted",
    OptimizationPromotion.target,
    OptimizationPromotion.promoted_at.desc(),
    OptimizationPromotion.id.desc(),
)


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


class UploadConflictError(TurnConflictError):
    pass


class InstalledSkillConflictError(RuntimeError):
    pass


class OptimizationConflictError(RuntimeError):
    pass


class OptimizationJobBusyError(OptimizationConflictError):
    pass


class OptimizationBusyError(RuntimeError):
    """Another optimization is running."""


class StaleRlmIncumbentError(OptimizationConflictError):
    pass


def upload_is_active(session: Session) -> bool:
    started = session.upload_started_at
    return started is not None and datetime.now(UTC) - started < UPLOAD_LEASE
