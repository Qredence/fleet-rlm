"""The image that sandboxes start from: its inputs, its name and its build."""

import asyncio
import hashlib
import shutil
import tempfile
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from functools import cache
from pathlib import Path
from typing import Any, Literal

from fleet_rlm import db as store
from fleet_rlm.accounts import Account, AccountNotReadyError, UserImage, open_daytona
from fleet_rlm.config import scrub_secrets
from fleet_rlm.interpreter import (
    AuthenticationError,
    DaytonaError,
    ImageNameTakenError,
    NotFoundError,
)
from fleet_rlm.resources import bundled
from fleet_rlm.runtime import Services
from fleet_rlm.skills import bundled_skills_dir

IMAGE_DOCKERFILE = "backend/snapshot/Dockerfile"
_FAILED = frozenset({"failed", "error"})
_BUILD_FAILURES = {
    "build_command": "a Dockerfile command failed",
    "build_deadline": "the build ran out of time",
    "image_too_large": "the image is too large",
    "platform": "Daytona had a platform failure, so build it again",
}


def image_context(root: Path) -> Path:
    """Lay out the build inputs at the repository paths the Dockerfile copies from."""
    source = bundled("snapshot")
    snapshot = root / "backend/snapshot"
    snapshot.mkdir(parents=True)
    for name in ("Dockerfile", "requirements.lock"):
        shutil.copy2(source / name, snapshot / name)
    shutil.copytree(
        bundled_skills_dir(),
        root / "backend/skills",
        ignore=shutil.ignore_patterns(".*", "__pycache__"),
    )
    return root


@cache
def user_image_name() -> str:
    """Name a user's image after its inputs, so they rebuild only when those change."""
    digest = hashlib.sha256()
    with tempfile.TemporaryDirectory() as tmp:
        root = image_context(Path(tmp) / "context")
        for path in sorted(root.rglob("*")):
            if path.is_file():
                name, content = path.relative_to(root).as_posix(), path.read_bytes()
                digest.update(f"{name}\0{len(content)}\0".encode() + content)
    return f"fleet-rlm-{digest.hexdigest()[:16]}"


def image_failed(image: Any) -> bool:
    return image.status in _FAILED


def image_failure(image: Any) -> str:
    cause = _BUILD_FAILURES.get(image.last_build.cause or "") if image.last_build else None
    return ": ".join(filter(None, (cause, image.error))) or "no reason given"


async def ensure_image(
    images: Any, name: str, *, region: str | None, on_build: Callable[[], None] = lambda: None
) -> Any:
    """Return the named image, or submit its build. A failed one is built again."""
    try:
        image = await images.get(name)
    except NotFoundError:
        image = None
    if image is not None:
        if not image_failed(image):
            return image
        with suppress(NotFoundError):
            await images.delete(image.id)
    on_build()
    with tempfile.TemporaryDirectory() as tmp:
        context = await asyncio.to_thread(image_context, Path(tmp) / "context")
        try:
            return await images.build_from_context(
                context, dockerfile=IMAGE_DOCKERFILE, name=name, region=region, cpu_arch="amd64"
            )
        except ImageNameTakenError:
            return await images.get(name)  # Another request submitted it first.


type ImageState = Literal["missing", "outdated", "building", "ready", "failed"]


async def image_state(account: Account) -> ImageState:
    if account.image is None:
        return "missing"
    if account.image.name != await asyncio.to_thread(user_image_name):
        return "outdated"
    return account.image.status


async def _save(runtime: Services, account: Account, image: UserImage) -> Account:
    if account.owner is None:
        raise RuntimeError("Account owner is required to save sandbox image metadata")
    await store.save_image(
        runtime.sessionmaker,
        account.owner,
        daytona_project_id=account.daytona_project_id,
        name=image.name,
        image_id=image.id,
        status=image.status,
        error=image.error,
    )
    return replace(account, image=image)


def _described(name: str, image: Any) -> UserImage:
    if image_failed(image):
        return UserImage(name, "failed", image.id, scrub_secrets(image_failure(image))[:500])
    return UserImage(name, "ready" if image.status == "ready" else "building", image.id)


async def start_user_image(runtime: Services, account: Account) -> Account:
    """Build Fleet's image in the user's Daytona account, or find the one already there."""
    name = await asyncio.to_thread(user_image_name)
    try:
        async with open_daytona(runtime, account) as daytona:
            image = _described(name, await ensure_image(daytona.v2.images, name, region=None))
    except AuthenticationError:
        image = UserImage(name, "failed", error="Daytona rejected your key. Replace it.")
    except DaytonaError as error:
        reason = scrub_secrets(str(error))[:500]
        image = UserImage(name, "failed", error=f"Daytona refused the build: {reason}")
    return await _save(runtime, account, image)


async def refresh_user_image(
    runtime: Services, account: Account, *, was: store.ImageStatus = "building"
) -> Account:
    """Ask Daytona whether a running build has ended, or whether a `ready` image is still there."""
    image = account.image
    if image is None or image.status != was or account.daytona_api_key is None:
        return account
    if image.id is None:
        raise RuntimeError("Sandbox image is missing a Daytona image ID")
    try:
        async with open_daytona(runtime, account) as daytona:
            latest = _described(image.name, await daytona.v2.images.get(image.id))
    except NotFoundError:
        latest = UserImage(image.name, "failed", error="The image was deleted. Build it again.")
    except DaytonaError:
        return account  # Asked again next time.
    return account if latest == image else await _save(runtime, account, latest)


async def require_user_sandbox(runtime: Services, account: Account) -> None:
    """Check that a user's sandboxes can start before a turn is created."""
    if account.owner is None:
        return
    if account.daytona_key_ciphertext is None:
        raise AccountNotReadyError("Add your Daytona key in Settings.")
    if account.daytona_api_key is None:
        raise AccountNotReadyError(
            "Fleet could not read your saved Daytona key. Enter it again in Settings."
        )
    state = await image_state(await refresh_user_image(runtime, account))
    if state == "building":
        raise AccountNotReadyError("Your sandbox image is still building. Try again soon.")
    if state != "ready":
        raise AccountNotReadyError("Build your sandbox image in Settings.")
