"""Versioned project instructions and skill policy, frozen per run, and project procedures."""

from alembic import op

revision = "0018_project_policy"
down_revision = "0017_project_files"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE projects
            ADD COLUMN instructions text NOT NULL DEFAULT ''
                CHECK (octet_length(instructions) <= 2048),
            ADD COLUMN skill_allowlist jsonb
                CHECK (skill_allowlist IS NULL OR jsonb_typeof(skill_allowlist) = 'array'),
            ADD COLUMN default_pins jsonb NOT NULL DEFAULT '[]'
                CHECK (jsonb_typeof(default_pins) = 'array'),
            ADD COLUMN policy_version bigint NOT NULL DEFAULT 0 CHECK (policy_version >= 0);
        ALTER TABLE runs ADD COLUMN project_policy jsonb;
        ALTER TABLE memories ADD CONSTRAINT ck_memories_procedure_scope
            CHECK (procedure_scope IS NULL OR procedure_scope IN ('session', 'project', 'global'));
    """)


def downgrade() -> None:
    op.execute("""
        UPDATE memories SET procedure_scope = 'session' WHERE procedure_scope = 'project';
        ALTER TABLE memories DROP CONSTRAINT ck_memories_procedure_scope;
        ALTER TABLE runs DROP COLUMN project_policy;
        ALTER TABLE projects
            DROP COLUMN policy_version,
            DROP COLUMN default_pins,
            DROP COLUMN skill_allowlist,
            DROP COLUMN instructions;
    """)
