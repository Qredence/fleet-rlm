"""Add project_members tenancy table and backfill existing projects."""

from alembic import op

revision = "0033_neon_auth_tenancy"
down_revision = "0032_neon_ai_gateway"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE project_members (
            project_id UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            user_id    TEXT NOT NULL CONSTRAINT ck_project_members_user_id
                       CHECK (user_id ~ '^(fleet:workspace|neon:[A-Za-z0-9._:@-]{1,128})$'),
            role       TEXT NOT NULL DEFAULT 'owner' CONSTRAINT ck_project_members_role
                       CHECK (role IN ('owner')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (project_id, user_id)
        )
        """
    )
    op.execute(
        "CREATE INDEX idx_project_members_user_project ON project_members (user_id, project_id)"
    )
    op.execute(
        """
        INSERT INTO project_members (project_id, user_id, role)
        SELECT id, 'fleet:workspace', 'owner'
        FROM projects
        ON CONFLICT DO NOTHING
        """
    )


def downgrade() -> None:
    raise NotImplementedError("Restore a backup branch instead")
