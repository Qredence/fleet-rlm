"""Retain declared thread results until project publication."""

from alembic import op

revision = "0020_deliverables"
down_revision = "0019_project_context"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE deliverables (
            id uuid PRIMARY KEY DEFAULT uuidv7(),
            run_id uuid NOT NULL REFERENCES runs ON DELETE CASCADE,
            file_id uuid NOT NULL,
            path text NOT NULL,
            object_key text NOT NULL UNIQUE,
            sha256 char(64) NOT NULL,
            size_bytes bigint NOT NULL CHECK(size_bytes >= 0),
            published_id uuid REFERENCES project_files ON DELETE SET NULL,
            UNIQUE(run_id, path)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE deliverables")
