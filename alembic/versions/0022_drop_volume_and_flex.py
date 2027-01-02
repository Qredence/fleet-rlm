"""Delete Volume datasets and Flex optimization runs with their columns.

Downgrade restores the columns, not the deleted rows.
"""

import sqlalchemy as sa
from alembic import op

revision = "0022_drop_volume_and_flex"
down_revision = "0021_project_direct_edits"


def upgrade() -> None:
    # Without program_kind, a Flex promotion would load as the RLM program on every turn.
    op.execute(
        "DELETE FROM optimization_promotions p USING optimization_jobs j "
        "WHERE j.id = p.job_id AND 'flex' IN (p.program_kind, j.program_kind)"
    )
    op.execute("DELETE FROM optimization_jobs WHERE program_kind = 'flex'")
    op.execute("DELETE FROM optimization_datasets WHERE storage_backend = 'daytona_volume'")
    op.drop_column("optimization_promotions", "program_kind")
    op.drop_column("optimization_jobs", "program_kind")
    op.drop_constraint(
        "ck_optimization_datasets_storage_backend", "optimization_datasets", type_="check"
    )
    op.drop_column("optimization_datasets", "storage_volume")
    op.drop_column("optimization_datasets", "storage_backend")


def downgrade() -> None:
    op.add_column(
        "optimization_datasets",
        sa.Column("storage_backend", sa.Text(), server_default=sa.text("'neon'"), nullable=False),
    )
    op.add_column("optimization_datasets", sa.Column("storage_volume", sa.Text(), nullable=True))
    op.create_check_constraint(
        "ck_optimization_datasets_storage_backend",
        "optimization_datasets",
        "storage_backend IN ('neon', 'daytona_volume')",
    )
    op.add_column("optimization_jobs", sa.Column("program_kind", sa.Text(), nullable=True))
    op.execute("UPDATE optimization_jobs SET program_kind = 'rlm' WHERE target = 'rlm'")
    op.add_column(
        "optimization_promotions",
        sa.Column("program_kind", sa.Text(), server_default=sa.text("'rlm'"), nullable=True),
    )
