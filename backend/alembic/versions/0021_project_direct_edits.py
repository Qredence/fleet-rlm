"""Allow project files saved directly without a source session.

Downgrade is irreversible once any ``project_files`` row has
``source_session_id IS NULL`` (committed, staging, or abandoned):
``SET NOT NULL`` fails atomically with ``NotNullViolation``. Never
downgrade across saved project data containing direct edits.
"""

from alembic import op

revision = "0021_project_direct_edits"
down_revision = "0020_deliverables"


def upgrade() -> None:
    op.execute("ALTER TABLE project_files ALTER COLUMN source_session_id DROP NOT NULL")


def downgrade() -> None:
    op.execute("ALTER TABLE project_files ALTER COLUMN source_session_id SET NOT NULL")
