"""The schema revision that startup requires, and saved model providers."""

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from fleet_rlm import db


async def test_schema_revision_check():
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    scripts = ScriptDirectory.from_config(config)
    (head,) = scripts.get_heads()
    previous = scripts.get_revision(head).down_revision
    database = create_engine("sqlite://")

    @asynccontextmanager
    async def connect():
        with database.connect() as connection:
            yield SimpleNamespace(run_sync=AsyncMock(side_effect=lambda fn: fn(connection)))

    engine = SimpleNamespace(connect=connect)
    try:
        with pytest.raises(RuntimeError, match="current: none"):
            await db.check_schema_revision(engine)
        with database.begin() as connection:
            connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32))"))
            connection.execute(
                text("INSERT INTO alembic_version VALUES (:revision)"), {"revision": previous}
            )
        with pytest.raises(RuntimeError, match=f"current: {previous}; expected: {head}"):
            await db.check_schema_revision(engine)
        with database.begin() as connection:
            connection.execute(
                text("UPDATE alembic_version SET version_num = :revision"), {"revision": head}
            )
        await db.check_schema_revision(engine)
    finally:
        database.dispose()


async def test_partial_provider_update_preserves_credentials_and_fences_old_versions(postgres):
    provider = await db.create_llm_provider(
        postgres,
        name=str(uuid4()),
        dialect="openai",
        api_key_ciphertext="stored",
        default_model="previous",
    )
    try:
        updated = await db.update_llm_provider(
            postgres, provider.id, expected_updated_at=provider.updated_at, default_model=None
        )
        assert updated is not None and updated.default_model is None
        assert updated.api_key_ciphertext == "stored"
        with pytest.raises(db.ProviderConflictError, match="already exists"):
            await db.create_llm_provider(postgres, name=provider.name, dialect="openai")
        with pytest.raises(db.ProviderConflictError, match="Provider changed"):
            await db.update_llm_provider(
                postgres,
                provider.id,
                expected_updated_at=provider.updated_at,
                api_key_ciphertext=None,
            )
    finally:
        await db.delete_llm_provider(postgres, provider.id)


async def test_llm_provider_branch_env_shape_constraint(postgres):
    valid = await db.create_llm_provider(
        postgres,
        name=str(uuid4()),
        dialect="neon_ai_gateway",
        credential_source="branch_env",
        base_url=None,
        api_key_ciphertext=None,
        api_key_hint=None,
    )
    try:
        assert valid.credential_source == "branch_env"
        for invalid_kwargs in (
            {"dialect": "openai", "credential_source": "branch_env"},
            {
                "dialect": "neon_ai_gateway",
                "credential_source": "branch_env",
                "base_url": "https://br-branch-123-api.ai.us-east-2.aws.neon.tech",
            },
            {
                "dialect": "neon_ai_gateway",
                "credential_source": "branch_env",
                "api_key_ciphertext": "encrypted",
            },
            {
                "dialect": "neon_ai_gateway",
                "credential_source": "branch_env",
                "api_key_hint": "nt_...1234",
            },
        ):
            with pytest.raises(IntegrityError, match="ck_llm_providers_branch_env_shape"):
                await db.create_llm_provider(postgres, name=str(uuid4()), **invalid_kwargs)
        for missing in (
            {"base_url": None},
            {"api_key_ciphertext": None},
            {"api_key_ciphertext": " "},
        ):
            credentials = {"base_url": "https://example.test", "api_key_ciphertext": "encrypted"}
            with pytest.raises(IntegrityError, match="ck_llm_providers_explicit_gateway"):
                await db.create_llm_provider(
                    postgres,
                    name=str(uuid4()),
                    dialect="neon_ai_gateway",
                    **(credentials | missing),
                )
    finally:
        await db.delete_llm_provider(postgres, valid.id)
