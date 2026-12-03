"""Allow report-only skill revision evaluation jobs."""

from alembic import op

revision = "0014_skill_revision_evaluation"
down_revision = "0013_memory_evaluation_jobs"
branch_labels = None
depends_on = None

_CONSTRAINT = "ck_optimization_jobs_target"


def upgrade() -> None:
    op.drop_constraint(_CONSTRAINT, "optimization_jobs", type_="check")
    op.create_check_constraint(
        _CONSTRAINT,
        "optimization_jobs",
        "target IN ('rlm', 'skills', 'memory', 'procedure_memory', 'skill_revision')",
    )


def downgrade() -> None:
    op.execute("DELETE FROM optimization_jobs WHERE target = 'skill_revision'")
    op.drop_constraint(_CONSTRAINT, "optimization_jobs", type_="check")
    op.create_check_constraint(
        _CONSTRAINT,
        "optimization_jobs",
        "target IN ('rlm', 'skills', 'memory', 'procedure_memory')",
    )
