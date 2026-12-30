"""The keys and models of a user who brings their own."""

from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field, SecretStr

from fleet_rlm import db as store
from fleet_rlm import llm
from fleet_rlm.accounts import Account, load_account, read_account
from fleet_rlm.http.access import AccountDep, PrincipalDep
from fleet_rlm.http.dependencies import OptionalText, RuntimeDep, protect_key
from fleet_rlm.http.models import validate_chat_model, validate_decision_model
from fleet_rlm.interpreter import (
    AuthenticationError,
    BadRequestError,
    DaytonaError,
    make_daytona_client,
)
from fleet_rlm.runtime import Runtime
from fleet_rlm.sandbox_image import image_state, refresh_user_image, start_user_image
from fleet_rlm.session_cleanup import drop_sandboxes

router = APIRouter(prefix="/account", tags=["account"])

type Missing = Literal["provider", "primary_model", "daytona_key", "sandbox_image"]

# Writing includes reading. Fleet deletes the sandboxes it creates and the images that fail.
_DAYTONA_PERMISSIONS = ("write:sandboxes", "delete:sandboxes", "write:images", "delete:images")


class AccountModels(BaseModel):
    """The saved choices. An empty sub-model follows the primary one."""

    llm_model: str | None = None
    sub_llm_model: str | None = None
    decision_model: str | None = None


class SandboxImageView(BaseModel):
    # An outdated image comes from an earlier Fleet version and has to be built again.
    status: Literal["outdated", "building", "ready", "failed"]
    error: str | None


class AccountView(BaseModel):
    # False for administrators and shared workspaces, which use the server's keys.
    uses_own_keys: bool
    can_store_keys: bool
    models: AccountModels
    tavily_key_hint: str | None
    daytona_key_hint: str | None
    sandbox_image: SandboxImageView | None
    # What to add before Fleet can answer, in the order to do it.
    missing: list[Missing]


class AccountModelsPatch(BaseModel, extra="forbid"):
    llm_model: OptionalText = None
    sub_llm_model: OptionalText = None
    decision_model: OptionalText = None


class KeyPayload(BaseModel, extra="forbid"):
    api_key: SecretStr = Field(min_length=1, max_length=4096)

    @property
    def submitted(self) -> str:
        key = self.api_key.get_secret_value().strip()
        if not key:
            raise HTTPException(422, "Enter an API key")
        return key


def _require_owner(principal: PrincipalDep) -> str:
    if principal.key_owner is None:
        raise HTTPException(403, "This account uses the server's keys")
    return principal.key_owner


OwnerDep = Annotated[str, Depends(_require_owner)]


async def _account_view(runtime: Runtime, owner: str | None) -> AccountView:
    can_store_keys = llm.encryption_configured(runtime.settings)
    if owner is None:
        return AccountView(
            uses_own_keys=False,
            can_store_keys=can_store_keys,
            models=AccountModels(),
            tavily_key_hint=None,
            daytona_key_hint=None,
            sandbox_image=None,
            missing=[],
        )
    row = await store.get_user_account(runtime.sessionmaker, owner)
    models = AccountModels.model_validate(row.models if row else {})
    missing: list[Missing] = []
    if models.llm_model is None:
        providers = await store.list_llm_providers(runtime.sessionmaker, owner=owner)
        if all(provider.dialect == "typesafe" for provider in providers):
            missing.append("provider")
        missing.append("primary_model")
    account = await refresh_user_image(runtime, await read_account(runtime.settings, owner, row))
    state = await image_state(account)
    if account.daytona_api_key is None:
        missing.append("daytona_key")
    if state != "ready":
        missing.append("sandbox_image")
    image = None
    if account.image is not None and state != "missing":
        image = SandboxImageView(status=state, error=account.image.error)
    return AccountView(
        uses_own_keys=True,
        can_store_keys=can_store_keys,
        models=models,
        tavily_key_hint=row.tavily_key_hint if row else None,
        daytona_key_hint=row.daytona_key_hint if row else None,
        sandbox_image=image,
        missing=missing,
    )


@router.get("")
async def get_account(runtime: RuntimeDep, principal: PrincipalDep) -> AccountView:
    return await _account_view(runtime, principal.key_owner)


@router.patch("/models")
async def choose_models(
    payload: AccountModelsPatch, runtime: RuntimeDep, owner: OwnerDep, account: AccountDep
) -> AccountView:
    changes = payload.model_dump(exclude_unset=True)
    try:
        for role, selection in changes.items():
            if selection is not None:
                check = validate_decision_model if role == "decision_model" else validate_chat_model
                await check(runtime, account, selection)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    if changes:
        await store.update_user_models(runtime.sessionmaker, owner, changes)
    return await _account_view(runtime, owner)


@router.put("/tavily-key")
async def save_tavily_key(payload: KeyPayload, runtime: RuntimeDep, owner: OwnerDep) -> AccountView:
    ciphertext, hint = protect_key(runtime.settings, payload.submitted)
    await store.set_tavily_key(runtime.sessionmaker, owner, ciphertext, hint)
    return await _account_view(runtime, owner)


@router.delete("/tavily-key")
async def delete_tavily_key(runtime: RuntimeDep, owner: OwnerDep) -> AccountView:
    await store.set_tavily_key(runtime.sessionmaker, owner, None, None)
    return await _account_view(runtime, owner)


async def _daytona_project(runtime: Runtime, key: str) -> str:
    """Check a Daytona key and return the Daytona project it works in."""
    settings = runtime.settings.model_copy(update={"daytona_api_key": SecretStr(key)})
    try:
        async with make_daytona_client(settings) as daytona:
            info = await daytona.v2.current_api_key()
    except (AuthenticationError, BadRequestError) as error:
        raise HTTPException(422, "Daytona rejected this key") from error
    except DaytonaError as error:
        raise HTTPException(503, "Fleet could not reach Daytona. Try again.") from error
    if lacking := [name for name in _DAYTONA_PERMISSIONS if name not in info.project_permissions]:
        raise HTTPException(422, f"This Daytona key also needs: {', '.join(lacking)}")
    return info.project_id


async def _change_daytona_key(
    runtime: Runtime, account: Account, key: store.DaytonaKey | None, background: BackgroundTasks
) -> None:
    if account.owner is None:
        raise RuntimeError("Account owner is required to update Daytona credentials")
    # A turn whose worker is gone must not block the change.
    await store.reap_stale_runs(
        runtime.sessionmaker, runtime.settings.stale_run_timeout_seconds, user_id=account.owner
    )
    held = await store.set_daytona_key(runtime.sessionmaker, account.owner, key)
    # `account` still has the previous key, which these sandboxes need.
    background.add_task(drop_sandboxes, runtime, account, held)


@router.put("/daytona-key")
async def save_daytona_key(
    payload: KeyPayload,
    runtime: RuntimeDep,
    owner: OwnerDep,
    account: AccountDep,
    background: BackgroundTasks,
) -> AccountView:
    """Save a key that Daytona accepts, then build Fleet's sandbox image in that account."""
    submitted = payload.submitted
    ciphertext, hint = protect_key(runtime.settings, submitted)
    project_id = await _daytona_project(runtime, submitted)
    key = store.DaytonaKey(ciphertext, hint, project_id)
    await _change_daytona_key(runtime, account, key, background)
    saved = await load_account(runtime.sessionmaker, runtime.settings, owner)
    await start_user_image(runtime, saved)
    return await _account_view(runtime, owner)


@router.delete("/daytona-key")
async def delete_daytona_key(
    runtime: RuntimeDep, owner: OwnerDep, account: AccountDep, background: BackgroundTasks
) -> AccountView:
    await _change_daytona_key(runtime, account, None, background)
    return await _account_view(runtime, owner)


@router.post("/sandbox-image")
async def build_sandbox_image(
    runtime: RuntimeDep, owner: OwnerDep, account: AccountDep
) -> AccountView:
    """Start or retry the image build. An image that is already there is kept."""
    if account.daytona_api_key is None:
        raise HTTPException(409, "Add your Daytona key first")
    await start_user_image(runtime, account)
    return await _account_view(runtime, owner)
