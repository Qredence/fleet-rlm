"""Say what each memory is and who owns it, and keep all installed Skills in one table."""

from alembic import op

revision = "0028_memories_and_skills"
down_revision = "0027_one_row_per_turn"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE workspace_settings RENAME COLUMN overrides_json TO overrides;

        DROP TRIGGER retain_project_memories ON sessions;
        DROP FUNCTION detach_project_memories();
        DROP TRIGGER immutable_project ON sessions;
        DROP FUNCTION reject_project_change();

        ALTER TABLE memories ADD COLUMN kind text, ADD COLUMN scope text;
        UPDATE memories m SET
            kind = CASE WHEN coalesce(source_run_id, origin_run_id) IS NULL
                THEN 'fact' ELSE 'procedure' END,
            scope = CASE WHEN project_id IS NOT NULL THEN 'project'
                WHEN session_id IS NULL OR procedure_scope = 'global' THEN 'global'
                ELSE 'session' END,
            origin_session_id = (
                SELECT id FROM sessions WHERE id = coalesce(m.session_id, m.origin_session_id)),
            origin_run_id = (
                SELECT id FROM runs WHERE id = coalesce(m.source_run_id, m.origin_run_id));
        UPDATE memories SET session_id = NULL WHERE scope <> 'session';
        ALTER TABLE memories
            DROP COLUMN source_run_id,
            DROP COLUMN procedure_scope,
            ALTER COLUMN kind SET NOT NULL,
            ALTER COLUMN scope SET NOT NULL,
            ADD CONSTRAINT ck_memories_kind CHECK (kind IN ('fact', 'procedure')),
            ADD CONSTRAINT ck_memories_scope CHECK (scope IN ('session', 'project', 'global')),
            ADD CONSTRAINT ck_memories_owner CHECK (
                (scope = 'session') = (session_id IS NOT NULL)
                AND (scope = 'project') = (project_id IS NOT NULL)),
            ADD CONSTRAINT uq_memories_origin_run_id UNIQUE (origin_run_id),
            ADD FOREIGN KEY (origin_session_id) REFERENCES sessions ON DELETE SET NULL,
            ADD FOREIGN KEY (origin_run_id) REFERENCES runs ON DELETE SET NULL;
        CREATE INDEX ix_memories_origin_session_id ON memories (origin_session_id);

        CREATE TABLE skills (
            id uuid PRIMARY KEY DEFAULT uuidv7(),
            project_id uuid REFERENCES projects ON DELETE CASCADE,
            name text NOT NULL,
            markdown text NOT NULL,
            CONSTRAINT ck_skills_size CHECK (octet_length(markdown) BETWEEN 1 AND 65536),
            CONSTRAINT uq_skills_name UNIQUE NULLS NOT DISTINCT (project_id, name)
        );
        INSERT INTO skills (project_id, name, markdown)
            SELECT NULL, name, markdown FROM installed_skills
            UNION ALL SELECT project_id, name, markdown FROM project_skills;
        DROP TABLE installed_skills, project_skills;
    """)


def downgrade() -> None:
    raise NotImplementedError("Restore a backup branch instead")
