"""Keep datasets, optimization runs and the versions they produce in Postgres."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0025_optimization_runs"
down_revision = "0024_drop_chatgpt_plan"

_PROGRAM = "program IN ('agent', 'skills', 'memory')"


def _id() -> sa.Column:
    return sa.Column("id", sa.Uuid(), primary_key=True, server_default=sa.text("uuidv7()"))


def _time(name: str, *, nullable: bool = False) -> sa.Column:
    default = None if nullable else sa.func.now()
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable, server_default=default)


def _json(name: str, default: str | None = None, *, nullable: bool = False) -> sa.Column:
    return sa.Column(
        name,
        JSONB(),
        nullable=nullable,
        server_default=sa.text(f"'{default}'::jsonb") if default else None,
    )


def upgrade() -> None:
    op.create_table(
        "datasets",
        _id(),
        sa.Column("program", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        _json("rows"),
        _time("created_at"),
        sa.CheckConstraint(_PROGRAM),
        sa.UniqueConstraint("program", "name"),
    )
    op.create_table(
        "optimization_runs",
        _id(),
        sa.Column("program", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("dataset", sa.Text(), nullable=False),
        _json("settings"),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'running'")),
        _json("progress", "{}"),
        _json("scores", "{}"),
        _json("cases", "[]"),
        _json("changes", "[]"),
        _json("state", nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("error", sa.Text()),
        sa.Column("mlflow_run_id", sa.Text()),
        _time("created_at"),
        _time("heartbeat_at"),
        _time("finished_at", nullable=True),
        sa.CheckConstraint(_PROGRAM),
        sa.CheckConstraint("kind IN ('evaluate', 'optimize')"),
        sa.CheckConstraint("status IN ('running', 'completed', 'failed', 'cancelled')"),
        sa.CheckConstraint("NOT active OR (status = 'completed' AND state IS NOT NULL)"),
    )
    op.create_index(
        "optimization_runs_one_running",
        "optimization_runs",
        ["status"],
        unique=True,
        postgresql_where=sa.text("status = 'running'"),
    )
    op.create_index(
        "optimization_runs_one_active",
        "optimization_runs",
        ["program"],
        unique=True,
        postgresql_where=sa.text("active"),
    )


def downgrade() -> None:
    op.drop_table("optimization_runs")
    op.drop_table("datasets")
