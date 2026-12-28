"""Decide whose keys a request spends: the server's, or a user's own.

With Neon Auth, only administrators use the server's keys. Every other user brings their own.
Nothing here falls back from a user's keys to the server's.
"""

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field

from pydantic import SecretStr

from . import db as store
from . import llm
from .config import Settings

_LOG = logging.getLogger(__name__)

NO_MODEL = ""


class AccountNotReadyError(ValueError):
    """The user has to add or replace a key, or choose a model, before Fleet can work."""


@dataclass(frozen=True, slots=True)
class Account:
    """Whose keys a request spends. `owner` is None for the server's."""

    owner: str | None = None
    # Every model role of a user, with NO_MODEL for a role left empty. Unused for the server.
    models: Mapping[str, str] = field(default_factory=dict)
    tavily_api_key: SecretStr | None = None

    def scope(self, settings: Settings) -> Settings:
        """Remove the server's keys from what a user's work can reach."""
        if self.owner is None:
            return settings
        return settings.model_copy(
            update={
                "llm_api_key": None,
                "llm_base_url": None,
                "neon_ai_gateway_base_url": None,
                "neon_ai_gateway_token": None,
                "tavily_api_key": self.tavily_api_key,
                "allow_private_llm_endpoints": False,
            }
        )

    def require_own_model(self, selected: str) -> None:
        """Refuse a model that the server's keys or environment would serve."""
        if self.owner is not None and not selected.startswith("provider/"):
            raise AccountNotReadyError(
                "Add a model provider and choose a primary model in Settings."
            )

    def require_ready(self) -> None:
        self.require_own_model(self.models.get("llm_model", NO_MODEL))


SERVER_ACCOUNT = Account()


def chosen_models(saved: Mapping[str, str]) -> dict[str, str]:
    """Fill in every model role. The sub-model defaults to the primary one."""
    models = {role: saved.get(role) or NO_MODEL for role in store.MODEL_ROLES}
    models["sub_llm_model"] = models["sub_llm_model"] or models["llm_model"]
    return models


async def load_account(
    sessionmaker: store.SessionFactory, settings: Settings, owner: str | None
) -> Account:
    if owner is None:
        return SERVER_ACCOUNT
    row = await store.get_user_account(sessionmaker, owner)
    if row is None:
        return Account(owner, chosen_models({}))
    tavily = None
    if row.tavily_key_ciphertext:
        try:
            tavily = SecretStr(
                await asyncio.to_thread(llm.decrypt_secret, row.tavily_key_ciphertext, settings)
            )
        except llm.CredentialEncryptionError:
            # Web research is optional, so it turns off instead of blocking the user's work.
            _LOG.warning("A stored Tavily key could not be read")
    return Account(owner, chosen_models(row.models), tavily)


async def require_account_keys(
    sessionmaker: store.SessionFactory,
    settings: Settings,
    account: Account,
    override: str | None = None,
) -> tuple[str, ...]:
    """Check that a user's keys can be read before work starts, and return them for redaction.

    The server's account returns nothing: `Settings.secrets` already covers its keys.
    """
    if account.owner is None:
        return ()
    account.require_ready()
    references = map(llm.parse_provider_model, (*account.models.values(), override))
    used = {reference[0] for reference in references if reference is not None}
    keys = [account.tavily_api_key.get_secret_value()] if account.tavily_api_key else []
    for provider in await store.list_llm_providers(sessionmaker, owner=account.owner):
        if provider.id not in used or provider.api_key_ciphertext is None:
            continue
        try:
            keys.append(
                await asyncio.to_thread(llm.decrypt_secret, provider.api_key_ciphertext, settings)
            )
        except llm.CredentialEncryptionError as error:
            raise AccountNotReadyError(
                f"Fleet could not read the saved key of {provider.name}. "
                "Enter it again in Settings."
            ) from error
    return tuple(keys)
