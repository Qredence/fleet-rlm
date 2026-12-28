"""Users' own keys and model choices."""

from collections.abc import Mapping

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert

from .models import JsonObject, SessionFactory, UserAccount
from .providers import lock_model_providers


async def get_user_account(db: SessionFactory, user_id: str) -> UserAccount | None:
    async with db() as connection:
        return await connection.get(UserAccount, user_id)


async def update_user_models(
    db: SessionFactory, user_id: str, changes: Mapping[str, str | None]
) -> JsonObject:
    """Save model choices. Null removes one. Each must use a provider of this user."""
    async with db.begin() as connection:
        await connection.execute(
            insert(UserAccount).values(user_id=user_id).on_conflict_do_nothing()
        )
        # Providers are locked before the account, in the order that deleting one uses.
        await lock_model_providers(connection, changes.values(), owner=user_id)
        account = await connection.get_one(UserAccount, user_id, with_for_update=True)
        merged = {**account.models, **changes}
        account.models = {role: model for role, model in merged.items() if model is not None}
        return account.models


async def set_tavily_key(
    db: SessionFactory, user_id: str, ciphertext: str | None, hint: str | None
) -> None:
    values = {"tavily_key_ciphertext": ciphertext, "tavily_key_hint": hint}
    async with db.begin() as connection:
        await connection.execute(
            insert(UserAccount)
            .values(user_id=user_id, **values)
            .on_conflict_do_update(
                index_elements=[UserAccount.user_id], set_={**values, "updated_at": func.now()}
            )
        )
