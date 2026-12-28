"""The keys and models of a user who brings their own."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, SecretStr

from .. import db as store
from .. import llm
from ..runtime import Runtime
from .access import AccountDep, PrincipalDep
from .dependencies import OptionalText, RuntimeDep, protect_key
from .models import validate_chat_model, validate_decision_model

router = APIRouter(prefix="/account", tags=["account"])

type Missing = Literal["provider", "primary_model"]


class AccountModels(BaseModel):
    """The saved choices. An empty sub-model follows the primary one."""

    llm_model: str | None = None
    sub_llm_model: str | None = None
    decision_model: str | None = None


class AccountView(BaseModel):
    # False for administrators and shared workspaces, which use the server's keys.
    uses_own_keys: bool
    can_store_keys: bool
    models: AccountModels
    tavily_key_hint: str | None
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
    return AccountView(
        uses_own_keys=True,
        can_store_keys=can_store_keys,
        models=models,
        tavily_key_hint=row.tavily_key_hint if row else None,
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
