"""Add neon_ai_gateway provider dialect and credential_source column."""

from alembic import op

revision = "0032_neon_ai_gateway"
down_revision = "0031_memory_origin_project"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE llm_providers DROP CONSTRAINT ck_llm_providers_dialect")
    op.execute(
        "ALTER TABLE llm_providers ADD CONSTRAINT ck_llm_providers_dialect "
        "CHECK (dialect IN ('openai', 'openai_compatible', 'anthropic', 'gemini', "
        "'openrouter', 'xai', 'groq', 'deepseek', 'ollama', 'vllm', 'typesafe', "
        "'neon_ai_gateway'))"
    )
    op.execute(
        "ALTER TABLE llm_providers ADD COLUMN credential_source text NOT NULL DEFAULT 'explicit'"
    )
    op.execute(
        "ALTER TABLE llm_providers ADD CONSTRAINT ck_llm_providers_credential_source "
        "CHECK (credential_source IN ('explicit', 'branch_env'))"
    )
    op.execute(
        "ALTER TABLE llm_providers ADD CONSTRAINT ck_llm_providers_branch_env_shape "
        "CHECK ("
        "credential_source <> 'branch_env' OR ("
        "dialect = 'neon_ai_gateway' "
        "AND base_url IS NULL "
        "AND api_key_ciphertext IS NULL "
        "AND api_key_hint IS NULL"
        "))"
    )
    op.execute(
        "ALTER TABLE llm_providers ADD CONSTRAINT ck_llm_providers_explicit_gateway "
        "CHECK ("
        "dialect <> 'neon_ai_gateway' OR credential_source <> 'explicit' OR ("
        "NULLIF(btrim(base_url), '') IS NOT NULL AND "
        "NULLIF(btrim(api_key_ciphertext), '') IS NOT NULL)"
        ")"
    )


def downgrade() -> None:
    raise NotImplementedError("Restore a backup branch instead")
