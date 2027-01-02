"""Retain shared knowledge independently of its source thread."""

from alembic import op

revision = "0019_project_context"
down_revision = "0018_project_policy"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE memories ADD COLUMN project_id uuid REFERENCES projects ON DELETE CASCADE,
            ADD COLUMN origin_session_id uuid, ADD COLUMN origin_run_id uuid;
        CREATE INDEX idx_memories_project ON memories(project_id);
        UPDATE memories m SET project_id=s.project_id, origin_session_id=s.id,
            origin_run_id=m.source_run_id FROM sessions s
            WHERE m.session_id=s.id AND s.project_id IS NOT NULL AND m.approved
            AND (m.source_run_id IS NULL OR m.procedure_scope='project');
        CREATE FUNCTION detach_project_memories() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            UPDATE memories SET session_id=NULL, source_run_id=NULL
            WHERE session_id=OLD.id AND project_id IS NOT NULL;
            RETURN OLD;
        END $$;
        CREATE TRIGGER retain_project_memories BEFORE DELETE ON sessions
            FOR EACH ROW EXECUTE FUNCTION detach_project_memories();
        CREATE TABLE project_skills (
            project_id uuid REFERENCES projects ON DELETE CASCADE,
            name text, markdown text NOT NULL, PRIMARY KEY(project_id,name)
        );
        ALTER TABLE project_files ADD COLUMN search_text text;
    """)


def downgrade() -> None:
    op.execute("""
        DROP TRIGGER retain_project_memories ON sessions;
        DROP FUNCTION detach_project_memories();
        DELETE FROM memories WHERE project_id IS NOT NULL AND session_id IS NULL;
        ALTER TABLE memories DROP COLUMN project_id, DROP COLUMN origin_session_id,
            DROP COLUMN origin_run_id;
        DROP TABLE project_skills;
        ALTER TABLE project_files DROP COLUMN search_text;
    """)
