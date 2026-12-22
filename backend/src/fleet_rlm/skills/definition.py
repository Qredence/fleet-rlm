"""What a Skill is, and the files and host tools it ships with."""

import hashlib
import importlib.util
import json
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ..config import Settings
from ..resources import bundled


def bundled_skills_dir() -> Path:
    return bundled("bundled_skills", "skills")


@dataclass(frozen=True, slots=True)
class SkillDefinition:
    name: str
    description: str
    body: str
    path: Path
    allowed_tools: tuple[str, ...] = ()
    mcp_servers: tuple[str, ...] = ()
    # SHA-256 of the exact SKILL.md bytes at registry load time.
    revision: str | None = None

    def unavailable_reason(self, settings: Settings) -> str | None:
        if self.name != "web-research" or not {"web_search", "web_open"}.intersection(
            self.allowed_tools
        ):
            return None
        if host_tools_path(self) is None:
            return "Fleet's host web tools require the bundled web-research skill."
        if not settings.tavily_api_key:
            return "Configure TAVILY_API_KEY on the Fleet host to use web-research."
        return None


_EXCLUDED_SUPPORT_SUFFIXES = frozenset({".pyc", ".pyo"})


def _bundled_skill_dir(skill: SkillDefinition) -> Path | None:
    if skill.path.parent.name != skill.name:
        return None
    bundled_root = bundled_skills_dir().resolve()
    if skill.path.parent.parent.resolve() != bundled_root:
        return None
    directory = skill.path.parent.resolve()
    if directory.parent != bundled_root or directory.name != skill.name or not directory.is_dir():
        return None
    return directory


def _is_excluded_support_path(relative: PurePosixPath) -> bool:
    if relative.as_posix() == "scripts/host_tools.py":
        return True
    if relative.suffix in _EXCLUDED_SUPPORT_SUFFIXES:
        return True
    return any(part.startswith(".") or part == "__pycache__" for part in relative.parts)


def _is_allowed_support_dir(current: Path, name: str) -> bool:
    return not name.startswith(".") and name != "__pycache__" and not (current / name).is_symlink()


def _collect_support_tree(root: Path, folder: str, out: dict[str, bytes]) -> None:
    subdir = root / folder
    if subdir.is_symlink() or not subdir.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(subdir, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = sorted(name for name in dirnames if _is_allowed_support_dir(current, name))
        for name in sorted(filenames):
            path = current / name
            rel = PurePosixPath(path.relative_to(root).as_posix())
            if _is_excluded_support_path(rel) or not stat.S_ISREG(path.lstat().st_mode):
                continue
            out[rel.as_posix()] = path.read_bytes()


def skill_support_files(skill: SkillDefinition) -> dict[str, bytes]:
    """Return bundled support files under scripts/ and references/ as sorted POSIX relpaths."""
    directory = _bundled_skill_dir(skill)
    if directory is None:
        return {}
    collected: dict[str, bytes] = {}
    for folder in ("references", "scripts"):
        _collect_support_tree(directory, folder, collected)
    return dict(sorted(collected.items()))


def skill_support_digest(files: Mapping[str, bytes]) -> str:
    """Deterministic SHA-256 over sorted (relpath, sha256(content)) pairs."""
    pairs = [[relpath, hashlib.sha256(files[relpath]).hexdigest()] for relpath in sorted(files)]
    return hashlib.sha256(json_text(pairs).encode("utf-8")).hexdigest()


def host_tools_path(skill: SkillDefinition) -> Path | None:
    directory = _bundled_skill_dir(skill)
    if directory is None:
        return None
    path = directory / "scripts" / "host_tools.py"
    return path if path.is_file() else None


def load_host_module(skill: SkillDefinition):
    path = host_tools_path(skill)
    if path is None:
        raise ValueError(f"No bundled host tools for {skill.name}")
    spec = importlib.util.spec_from_file_location("fleet_skill_" + skill.name, path)
    if spec is None or spec.loader is None:
        raise ValueError(f"Cannot load bundled tools for {skill.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def json_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
