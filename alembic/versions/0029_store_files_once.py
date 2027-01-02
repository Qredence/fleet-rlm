"""Record every stored object once, and let thread and project files point at it."""

import sqlalchemy as sa
from alembic import op

revision = "0029_store_files_once"
down_revision = "0028_memories_and_skills"
branch_labels = None
depends_on = None

_NOTHING = "ON CONFLICT (key) DO NOTHING"


def upgrade() -> None:
    op.create_table(
        "objects",
        sa.Column("key", sa.Text(), primary_key=True),
        sa.Column("sha256", sa.CHAR(64), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("search_text", sa.Text()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_objects_sha256"),
        sa.CheckConstraint("size_bytes >= 0", name="ck_objects_size_bytes"),
    )
    columns = "INSERT INTO objects (key, sha256, size_bytes"
    op.execute(
        f"{columns}, search_text, created_at) SELECT object_key, sha256, size_bytes, search_text, "
        f"created_at FROM project_files {_NOTHING}"
    )
    op.execute(
        f"{columns}, created_at) SELECT object_key, sha256, size_bytes, created_at FROM files "
        f"{_NOTHING}"
    )
    # Nothing points at the rest, so the next sweep deletes them. It only reads their key.
    op.execute(f"{columns}) SELECT object_key, sha256, size_bytes FROM deliverables {_NOTHING}")
    op.execute(
        f"{columns}) SELECT object_key, repeat('0', 64), 0 FROM workspace_object_cleanup {_NOTHING}"
    )
    op.drop_table("deliverables")
    op.drop_table("workspace_object_cleanup")
    op.drop_column("sessions", "upload_key")
    op.drop_column("sessions", "upload_started_at")

    op.create_foreign_key("fk_files_object_key", "files", "objects", ["object_key"], ["key"])
    op.create_index("ix_files_object_key", "files", ["object_key"])
    op.drop_column("files", "sha256")
    op.drop_column("files", "size_bytes")

    op.execute("DELETE FROM project_files WHERE state <> 'committed'")
    # Dropping a column also drops the constraints and indexes that name it.
    for column in (
        "request_id",
        "request_digest",
        "expected_file_id",
        "sha256",
        "size_bytes",
        "source_version",
        "search_text",
        "state",
        "retry_at",
    ):
        op.drop_column("project_files", column)
    op.drop_constraint("project_files_object_key_key", "project_files")
    op.create_foreign_key(
        "fk_project_files_object_key", "project_files", "objects", ["object_key"], ["key"]
    )
    op.create_index("ix_project_files_object_key", "project_files", ["object_key"])
    op.alter_column("project_files", "id", server_default=sa.text("uuidv7()"))
    op.alter_column("project_files", "revision", nullable=False)
    op.create_check_constraint("ck_project_files_revision", "project_files", "revision > 0")
    op.create_check_constraint(
        "ck_project_files_source_kind",
        "project_files",
        "source_kind IN ('input', 'artifact', 'answer', 'edit')",
    )
    op.create_index(
        "idx_project_heads", "project_files", ["project_id", "path", sa.text("revision DESC")]
    )


def downgrade() -> None:
    raise NotImplementedError("Restore a backup branch instead")
