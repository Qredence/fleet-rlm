"""Decide whose keys a request spends: the server's, or a user's own.

With Neon Auth, only administrators use the server's keys. Every other user brings their own.
Nothing here falls back from a user's keys to the server's.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from pydantic import SecretStr

from fleet_rlm import db as store
from fleet_rlm import llm
from fleet_rlm.config import Settings
from fleet_rlm.interpreter import AsyncDaytona, make_daytona_client
from fleet_rlm.runtime import Services

_LOG = logging.getLogger(__name__)

NO_MODEL = ""


class AccountNotReadyError(ValueError):
    """The user has to add or replace a key, or choose a model, before Fleet can work."""


@dataclass(frozen=True, slots=True)
class UserImage:
    """The sandbox image in a user's Daytona account."""

    name: str
    status: store.ImageStatus
    id: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class Account:
    """Whose keys a request spends. `owner` is None for the server's."""

    owner: str | None = None
    # Every model role of a user, with NO_MODEL for a role left empty. Unused for the server.
    models: Mapping[str, str] = field(default_factory=dict)
    tavily_api_key: SecretStr | None = None
    # None when no key is saved, or when the saved one can't be read.
    daytona_api_key: SecretStr | None = None
    daytona_key_ciphertext: str | None = field(default=None, repr=False)
    daytona_project_id: str | None = None
    image: UserImage | None = None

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
                # The SDK refuses an empty key instead of reading one from the environment.
                "daytona_api_key": self.daytona_api_key or SecretStr(""),
                "daytona_image": self.image.name if self.image else "",
                # The user's default region. The server's may not exist for them.
                "daytona_region": None,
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
    return await read_account(settings, owner, row)


async def read_account(settings: Settings, owner: str, row: store.UserAccount | None) -> Account:
    if row is None:
        return Account(owner, chosen_models({}))
    image = None
    if row.image_name is not None and row.image_status is not None:
        image = UserImage(row.image_name, row.image_status, row.image_id, row.image_error)
    return Account(
        owner,
        chosen_models(row.models),
        # Web research is optional, so an unreadable key turns it off.
        tavily_api_key=await _read_key(settings, "Tavily", row.tavily_key_ciphertext),
        daytona_api_key=await _read_key(settings, "Daytona", row.daytona_key_ciphertext),
        daytona_key_ciphertext=row.daytona_key_ciphertext,
        daytona_project_id=row.daytona_project_id,
        image=image,
    )


async def _read_key(settings: Settings, service: str, ciphertext: str | None) -> SecretStr | None:
    if ciphertext is None:
        return None
    try:
        return SecretStr(await asyncio.to_thread(llm.decrypt_secret, ciphertext, settings))
    except llm.CredentialEncryptionError:
        _LOG.warning("A stored %s key could not be read", service)
        return None


@asynccontextmanager
async def open_daytona(runtime: Services, account: Account) -> AsyncGenerator[AsyncDaytona]:
    """The server's shared client, or a user's own for as long as this is open."""
    if account.owner is None:
        yield runtime.daytona
        return
    async with make_daytona_client(account.scope(runtime.settings)) as daytona:
        yield daytona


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
    own = (account.tavily_api_key, account.daytona_api_key)
    keys = [key.get_secret_value() for key in own if key is not None]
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
