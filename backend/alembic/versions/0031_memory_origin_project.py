"""Preserve memory origin_project_id across global promotion and invalidate spawn_agent states."""

from alembic import op

revision = "0031_memory_origin_project"
down_revision = "0030_project_only_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE memories "
        "ADD COLUMN origin_project_id uuid REFERENCES projects(id) ON DELETE SET NULL"
    )
    op.execute("CREATE INDEX ix_memories_origin_project_id ON memories (origin_project_id)")
    op.execute(
        "UPDATE memories m "
        "SET origin_project_id = COALESCE("
        "    m.project_id, "
        "    (SELECT s.project_id FROM sessions s WHERE s.id = m.origin_session_id)"
        ") "
        "WHERE m.origin_project_id IS NULL"
    )
    # Invalidate any pre-0.18 optimized agent prompt state that still instructs the model
    # to invoke the removed spawn_agent() REPL helper (preserves run history and scores).
    op.execute(
        "UPDATE optimization_runs "
        "SET active = false, state = NULL "
        "WHERE program = 'agent' "
        "  AND state IS NOT NULL "
        "  AND state::text LIKE '%spawn_agent%'"
    )


def downgrade() -> None:
    raise NotImplementedError("Restore a backup branch instead")
