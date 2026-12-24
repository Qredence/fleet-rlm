"""Drop the old optimizer's jobs, promotions and datasets.

This cannot be undone. Restore a backup branch to get the rows back.
"""

from alembic import op

revision = "0026_drop_old_optimizer"
down_revision = "0025_optimization_runs"


def upgrade() -> None:
    op.drop_table("optimization_promotions")
    op.drop_table("optimization_jobs")
    op.drop_table("optimization_datasets")


def downgrade() -> None:
    raise NotImplementedError("Restore a backup branch instead")
