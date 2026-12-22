"""Locate files shipped with Fleet, whether installed from a wheel or run from a checkout."""

from functools import cache
from pathlib import Path

PACKAGE_ROOT = Path(__file__).parent
BACKEND_ROOT = PACKAGE_ROOT.resolve().parents[1]


def bundled(name: str, checkout: str | None = None) -> Path:
    """Data the wheel packages inside fleet_rlm and a checkout keeps in backend/."""
    packaged = PACKAGE_ROOT / name
    return packaged if packaged.exists() else BACKEND_ROOT / (checkout or name)


@cache
def guest_script(name: str) -> str:
    """The code of a script in guest/. These run inside a sandbox and are never imported here."""
    return (PACKAGE_ROOT / "guest" / f"{name}.py").read_text(encoding="utf-8")


def source_files(*names: str) -> dict[str, bytes]:
    """Read the code of each module or package, so splitting a module keeps it fingerprinted."""
    files: dict[str, bytes] = {}
    for name in names:
        module = PACKAGE_ROOT / f"{name}.py"
        paths = [module] if module.is_file() else sorted((PACKAGE_ROOT / name).rglob("*.py"))
        if not paths:
            raise FileNotFoundError(f"fleet_rlm.{name} has no source files")
        files |= {path.relative_to(PACKAGE_ROOT).as_posix(): path.read_bytes() for path in paths}
    return files
