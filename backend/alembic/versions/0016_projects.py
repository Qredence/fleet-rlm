"""Optional, immutable session membership."""

from alembic import op

revision = "0016_projects"
down_revision = "0015_installed_skills"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE projects (
            id uuid PRIMARY KEY DEFAULT uuidv7(),
            name text NOT NULL,
            revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            archived_at timestamptz
        );
        ALTER TABLE sessions ADD COLUMN project_id uuid REFERENCES projects(id) ON DELETE RESTRICT;
        CREATE INDEX ix_sessions_project_id ON sessions(project_id);
        CREATE FUNCTION reject_project_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Session project cannot change' USING ERRCODE = '23514';
        END $$;
        CREATE TRIGGER immutable_project BEFORE UPDATE OF project_id ON sessions
        FOR EACH ROW WHEN (OLD.project_id IS DISTINCT FROM NEW.project_id)
        EXECUTE FUNCTION reject_project_change();
    """)


def downgrade() -> None:
    op.execute("""
        DROP TRIGGER immutable_project ON sessions;
        DROP FUNCTION reject_project_change();
        ALTER TABLE sessions DROP COLUMN project_id;
        DROP TABLE projects;
    """)
