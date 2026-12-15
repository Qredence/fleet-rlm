"""Project publication receipts and immutable versions."""

from alembic import op

revision = "0017_project_files"
down_revision = "0016_projects"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE project_files (
            id uuid PRIMARY KEY,
            project_id uuid NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
            path text NOT NULL,
            request_id uuid NOT NULL,
            request_digest char(64) NOT NULL,
            expected_file_id uuid,
            object_key text NOT NULL UNIQUE,
            sha256 char(64) NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
            size_bytes bigint NOT NULL CHECK (size_bytes >= 0),
            source_session_id uuid NOT NULL,
            source_file_id uuid,
            source_run_id uuid,
            source_version text,
            source_kind text NOT NULL,
            dependency_ids jsonb,
            state text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            retry_at timestamptz NOT NULL,
            revision bigint,
            UNIQUE(project_id, request_id),
            UNIQUE(project_id, revision),
            CHECK ((state = 'committed' AND revision IS NOT NULL AND revision > 0)
                OR (state IN ('staging','abandoned') AND revision IS NULL))
        );
        CREATE INDEX idx_project_heads ON project_files(project_id, path, revision DESC)
            WHERE state = 'committed';
        CREATE INDEX idx_project_recovery ON project_files(retry_at)
            WHERE state <> 'committed';
    """)


def downgrade() -> None:
    op.drop_table("project_files")
