"""Locate files shipped with Fleet, whether installed from a wheel or run from a checkout."""

from functools import cache
from pathlib import Path

PACKAGE_ROOT = Path(__file__).parent
PROJECT_ROOT = PACKAGE_ROOT.resolve().parents[1]


def bundled(name: str, checkout: str | None = None) -> Path:
    """Data the wheel packages inside fleet_rlm and a checkout keeps at the project root."""
    packaged = PACKAGE_ROOT / name
    return packaged if packaged.exists() else PROJECT_ROOT / (checkout or name)


@cache
def guest_script(name: str) -> str:
    """The code of sandbox/guest_<name>.py. It runs inside a sandbox and is never imported here."""
    return (PACKAGE_ROOT / "sandbox" / f"guest_{name}.py").read_text(encoding="utf-8")
