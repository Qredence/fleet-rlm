"""Store each user's own model, Daytona and Tavily keys."""

from alembic import op

revision = "0034_user_accounts"
down_revision = "0033_neon_auth_tenancy"
branch_labels = None
depends_on = None

_USER_ID = "'^neon:[A-Za-z0-9._:@-]{1,128}$'"


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE user_accounts (
            user_id                TEXT PRIMARY KEY CONSTRAINT ck_user_accounts_user_id
                                   CHECK (user_id ~ {_USER_ID}),
            models                 JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            tavily_key_ciphertext  TEXT,
            tavily_key_hint        TEXT,
            daytona_key_ciphertext TEXT,
            daytona_key_hint       TEXT,
            daytona_project_id     TEXT,
            image_id               TEXT,
            image_name             TEXT,
            image_status           TEXT CONSTRAINT ck_user_accounts_image_status
                                   CHECK (image_status IN ('building', 'ready', 'failed')),
            image_error            TEXT,
            created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT ck_user_accounts_tavily_key
                CHECK ((tavily_key_ciphertext IS NULL) = (tavily_key_hint IS NULL)),
            CONSTRAINT ck_user_accounts_daytona_key CHECK (
                num_nulls(daytona_key_ciphertext, daytona_key_hint, daytona_project_id) IN (0, 3)
            ),
            CONSTRAINT ck_user_accounts_image CHECK (
                num_nulls(image_id, image_name, image_status) = 3
                OR (image_name IS NOT NULL AND image_status IS NOT NULL
                    AND daytona_key_ciphertext IS NOT NULL
                    AND (image_status = 'failed' OR image_id IS NOT NULL))
            )
        )
        """
    )
    op.execute(
        "ALTER TABLE llm_providers ADD COLUMN owner_user_id TEXT "
        f"CONSTRAINT ck_llm_providers_owner CHECK (owner_user_id ~ {_USER_ID})"
    )
    # A user's provider always has its own key and its official address.
    op.execute(
        "ALTER TABLE llm_providers ADD CONSTRAINT ck_llm_providers_user_shape CHECK ("
        "owner_user_id IS NULL OR ("
        "credential_source = 'explicit' AND base_url IS NULL "
        "AND NULLIF(btrim(api_key_ciphertext), '') IS NOT NULL "
        "AND dialect IN ('openai', 'anthropic', 'gemini', 'openrouter', 'xai', 'groq', "
        "'deepseek', 'typesafe')))"
    )
    op.execute("ALTER TABLE llm_providers DROP CONSTRAINT uq_llm_providers_name")
    op.execute(
        "ALTER TABLE llm_providers ADD CONSTRAINT uq_llm_providers_name "
        "UNIQUE NULLS NOT DISTINCT (owner_user_id, name)"
    )
    # Whose Daytona account holds the thread's sandbox. Null means the server's.
    op.execute(
        "ALTER TABLE sessions ADD COLUMN sandbox_user_id TEXT "
        f"CONSTRAINT ck_sessions_sandbox_user_id CHECK (sandbox_user_id ~ {_USER_ID})"
    )


def downgrade() -> None:
    raise NotImplementedError("Restore a backup branch instead")
