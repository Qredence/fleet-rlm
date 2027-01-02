"""Retain original thread files while their completed runs exist."""

from alembic import op

revision = "0035_run_files"
down_revision = "0032_neon_ai_gateway"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE run_files (
          id UUID PRIMARY KEY DEFAULT uuidv7(),
          run_id UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
          object_key TEXT NOT NULL REFERENCES objects(key),
          path TEXT NOT NULL,
          role TEXT NOT NULL
        )
    """)
    op.create_index("ix_run_files_run_id", "run_files", ["run_id"])
    op.create_index("ix_run_files_object_key", "run_files", ["object_key"])


def downgrade() -> None:
    op.drop_table("run_files")
