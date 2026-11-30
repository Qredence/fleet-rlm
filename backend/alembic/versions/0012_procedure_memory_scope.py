"""Separate procedure memory recall scope from its source session."""

import sqlalchemy as sa
from alembic import op

revision = "0012_procedure_memory_scope"
down_revision = "0011_session_reasoning_override"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("memories", sa.Column("procedure_scope", sa.Text(), nullable=True))
    op.add_column("memories", sa.Column("suggested_scope", sa.Text(), nullable=True))
    op.execute("UPDATE memories SET procedure_scope = 'session' WHERE source_run_id IS NOT NULL")


def downgrade() -> None:
    op.drop_column("memories", "suggested_scope")
    op.drop_column("memories", "procedure_scope")
