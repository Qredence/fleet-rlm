"""Store installed skills in Postgres so every worker sees the same installs."""

import sqlalchemy as sa
from alembic import op

revision = "0015_installed_skills"
down_revision = "0014_skill_revision_evaluation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "installed_skills",
        sa.Column("name", sa.Text(), primary_key=True),
        sa.Column("markdown", sa.Text(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_installed_skills_sha256"),
        sa.CheckConstraint(
            "octet_length(markdown) BETWEEN 1 AND 65536", name="ck_installed_skills_size"
        ),
    )


def downgrade() -> None:
    op.drop_table("installed_skills")
