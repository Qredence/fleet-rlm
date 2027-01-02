"""Keep one row per turn. Delete sub-agent rows, which no code reads, and the old history column."""

import sqlalchemy as sa
from alembic import op

revision = "0027_one_row_per_turn"
down_revision = "0026_drop_old_optimizer"


def upgrade() -> None:
    op.execute("DELETE FROM runs WHERE parent_run_id IS NOT NULL")
    for name in (
        "uq_runs_one_running_root_per_session",
        "idx_runs_session_roots",
        "idx_runs_session_id",
        "idx_runs_parent_run_id",
        "idx_runs_root_tree",
    ):
        op.drop_index(name, table_name="runs")
    # Dropping a column also drops its checks and its foreign key.
    for column in ("parent_run_id", "root_run_id", "depth", "kind"):
        op.drop_column("runs", column)
    op.drop_column("sessions", "history_json")
    op.create_index(
        "uq_runs_one_running",
        "runs",
        ["session_id"],
        unique=True,
        postgresql_where=sa.text("status = 'running'"),
    )
    op.create_index("idx_runs_session", "runs", ["session_id", sa.text("id DESC")])


def downgrade() -> None:
    raise NotImplementedError("Restore a backup branch instead")
