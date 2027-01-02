"""Clear the ChatGPT plan models that threads chose, so they use the workspace default.

Downgrade cannot restore the choices.
"""

from alembic import op

revision = "0024_drop_chatgpt_plan"
down_revision = "0023_drop_memory_evaluations"


def upgrade() -> None:
    op.execute(
        "UPDATE sessions SET model_override = NULL, reasoning_override = NULL "
        "WHERE model_override LIKE 'chatgpt/%'"
    )


def downgrade() -> None:
    pass
