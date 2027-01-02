"""Require every session to belong to a project and allow only project/global fact memories.

Pre-0.18 deployments could auto-approve global facts from standalone sessions without explicit
human promotion; upgrade purges those legacy session/global fact rows so project turns only recall
explicitly promoted global facts going forward.
"""

from alembic import op

revision = "0030_project_only_sessions"
down_revision = "0029_store_files_once"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Defer origin FKs BEFORE deleting sessions so removing a session that owns both runs
    # (CASCADE -> origin_run_id SET NULL) and memories (origin_session_id SET NULL) works
    # regardless of Postgres trigger OID order on upgraded databases.
    op.execute(
        "ALTER TABLE memories "
        "ALTER CONSTRAINT memories_origin_run_id_fkey DEFERRABLE INITIALLY DEFERRED, "
        "ALTER CONSTRAINT memories_origin_session_id_fkey DEFERRABLE INITIALLY DEFERRED"
    )
    op.execute("DELETE FROM sessions WHERE project_id IS NULL")
    # Purge legacy session/global facts (pre-0.18 auto-approval had no explicit promotion review).
    op.execute("DELETE FROM memories WHERE kind = 'fact' AND scope IN ('session', 'global')")
    op.execute(
        "UPDATE runs r SET project_revision = p.revision "
        "FROM sessions s JOIN projects p ON p.id = s.project_id "
        "WHERE r.session_id = s.id AND r.project_revision IS NULL"
    )
    op.execute(
        "UPDATE runs SET project_policy = jsonb_build_object("
        "'version', 0, 'instructions', '', 'skill_allowlist', NULL, 'default_pins', '[]'::jsonb"
        ") WHERE project_policy IS NULL"
    )
    op.alter_column("sessions", "project_id", nullable=False)
    op.alter_column("runs", "project_revision", nullable=False)
    op.alter_column("runs", "project_policy", nullable=False)
    op.execute("ALTER TABLE runs DROP CONSTRAINT IF EXISTS runs_project_revision_check")
    op.create_check_constraint("ck_runs_project_revision", "runs", "project_revision >= 0")
    op.execute(
        "ALTER TABLE memories ADD CONSTRAINT ck_memories_fact_scope "
        "CHECK (kind <> 'fact' OR scope IN ('project', 'global')) NOT VALID"
    )
    op.execute("ALTER TABLE memories VALIDATE CONSTRAINT ck_memories_fact_scope")


def downgrade() -> None:
    raise NotImplementedError("Restore a backup branch instead")
