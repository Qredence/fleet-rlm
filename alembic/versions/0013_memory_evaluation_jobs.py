"""Link report-only evaluation jobs to procedure memories."""

import sqlalchemy as sa
from alembic import op

revision = "0013_memory_evaluation_jobs"
down_revision = "0012_procedure_memory_scope"
branch_labels = None
depends_on = None


def upgrade() -> None:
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
        "target IN ('rlm', 'skills', 'memory', 'procedure_memory')",
    )


def downgrade() -> None:
    op.execute("DELETE FROM optimization_jobs WHERE target = 'procedure_memory'")
    op.drop_constraint("ck_optimization_jobs_target", "optimization_jobs", type_="check")
    op.create_check_constraint(
        "ck_optimization_jobs_target", "optimization_jobs", "target IN ('rlm', 'skills', 'memory')"
    )
    op.drop_index("idx_optimization_jobs_memory_id", table_name="optimization_jobs")
    op.drop_constraint("fk_optimization_jobs_memory_id", "optimization_jobs", type_="foreignkey")
    op.drop_column("optimization_jobs", "memory_id")
