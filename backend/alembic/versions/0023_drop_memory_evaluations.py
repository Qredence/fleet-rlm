"""Delete the procedure memory benchmark's jobs and their link to memories.

Downgrade restores the column, not the deleted rows.
"""

import sqlalchemy as sa
from alembic import op

revision = "0023_drop_memory_evaluations"
down_revision = "0022_drop_volume_and_flex"


def upgrade() -> None:
    op.execute("DELETE FROM optimization_jobs WHERE target = 'procedure_memory'")
    op.drop_constraint("ck_optimization_jobs_target", "optimization_jobs", type_="check")
    op.create_check_constraint(
        "ck_optimization_jobs_target",
        "optimization_jobs",
        "target IN ('rlm', 'skills', 'memory', 'skill_revision')",
    )
    # Dropping the column drops its index and foreign key.
    op.drop_column("optimization_jobs", "memory_id")


def downgrade() -> None:
    op.add_column("optimization_jobs", sa.Column("memory_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_optimization_jobs_memory_id",
        "optimization_jobs",
        "memories",
        ["memory_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index("idx_optimization_jobs_memory_id", "optimization_jobs", ["memory_id"])
    op.drop_constraint("ck_optimization_jobs_target", "optimization_jobs", type_="check")
    op.create_check_constraint(
        "ck_optimization_jobs_target",
        "optimization_jobs",
        "target IN ('rlm', 'skills', 'memory', 'procedure_memory', 'skill_revision')",
    )
