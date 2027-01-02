"""Skill definitions: parse them, list them and render them into the model's input."""

import hashlib
import importlib.util
import json
import logging
import os
import re
import stat
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Annotated, Self

import dspy
import yaml
from dspy import CodeExecutionError
from pydantic import (
    AfterValidator,
    AliasChoices,
    BaseModel,
    BeforeValidator,
    Field,
    Strict,
    StringConstraints,
    ValidationError,
)

from fleet_rlm.config import Settings
from fleet_rlm.resources import bundled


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


MAX_SKILL_BYTES = 64 * 1024


def parse_installed_skill(content: bytes) -> SkillDefinition:
    """Installed skills are data only, so their path never names a shipped skill directory."""
    if b"\x00" in content:
        raise ValueError("SKILL.md must not contain NUL characters")
    skill = parse_skill(content, Path("SKILL.md"))
    return replace(
        skill,
        path=Path("installed") / skill.name / "SKILL.md",
    )


def load_skill(path: Path, *, bundled: bool = False) -> SkillDefinition:
    skill = parse_skill(path.read_bytes(), path, strict=bundled)
    if bundled and skill.name != path.parent.name:
        raise ValueError(f"{path}: skill name must match its directory")
    return skill


def _split_names(value: object) -> object:
    return value.split() if isinstance(value, str) else value


_NonEmptyText = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1)]
_Names = Annotated[
    list[_NonEmptyText],
    Strict(),
    BeforeValidator(_split_names),
    AfterValidator(lambda names: list(dict.fromkeys(names))),
]


class _Frontmatter(BaseModel):
    name: _NonEmptyText
    description: _NonEmptyText
    allowed_tools: _Names = Field(
        default=[], validation_alias=AliasChoices("allowed_tools", "allowed-tools")
    )
    mcp_servers: _Names = []


def _read_frontmatter(text: str, path: Path) -> tuple[_Frontmatter, str]:
    """Split a SKILL.md document into its validated YAML header and its instructions."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        raise ValueError(f"{path}: expected YAML frontmatter")
    try:
        end = next(index for index, line in enumerate(lines[1:], 1) if line.strip() == "---")
        metadata = yaml.safe_load("".join(lines[1:end]))
    except (StopIteration, yaml.YAMLError) as error:
        raise ValueError(f"{path}: invalid YAML frontmatter") from error
    if not isinstance(metadata, dict):
        raise ValueError(f"{path}: expected a frontmatter mapping")
    try:
        header = _Frontmatter.model_validate(metadata)
    except ValidationError as error:
        field = error.errors()[0]["loc"][0]
        rule = (
            "be a nonempty string" if field in {"name", "description"} else "contain nonempty names"
        )
        raise ValueError(f"{path}: {field} must {rule}") from error
    return header, "".join(lines[end + 1 :]).strip()


def parse_skill(content: bytes, path: Path, *, strict: bool = True) -> SkillDefinition:
    """Read a SKILL.md document. Bundled and installed Skills must meet the strict rules."""
    if strict and len(content) > MAX_SKILL_BYTES:
        raise ValueError("SKILL.md must be at most 64 KiB")
    header, body = _read_frontmatter(content.decode("utf-8"), path)
    if strict:
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", header.name) or len(header.name) > 64:
            raise ValueError(
                "Skill name must be a lowercase kebab-case name of up to 64 characters"
            )
        if len(header.description) > 1024:
            raise ValueError("Skill description must be at most 1024 characters")
        if not body:
            raise ValueError("SKILL.md must include instructions after its frontmatter")
    return SkillDefinition(
        header.name,
        header.description,
        body,
        path,
        tuple(header.allowed_tools),
        tuple(header.mcp_servers),
        revision=hashlib.sha256(content).hexdigest(),
    )


_LOG = logging.getLogger(__name__)


type SkillLabelNames = Mapping[str, tuple[str, str | None]]


def leading_skill_pins(task: str, known: Collection[str]) -> Iterator[str]:
    for token in task.split():
        name = token.removeprefix("@")
        if not token.startswith("@") or name not in known:
            break
        yield name


@dataclass(frozen=True, slots=True)
class SkillRegistry:
    skills: tuple[SkillDefinition, ...]

    @classmethod
    def load(cls, skills_dir: Path, *, fallback_to_bundled: bool = False) -> SkillRegistry:
        shipped = bundled_skills_dir().resolve()
        paths = sorted(skills_dir.glob("*/SKILL.md"))
        if not paths and (fallback_to_bundled or skills_dir == Path("skills")):
            paths = sorted(shipped.glob("*/SKILL.md"))
        skills = tuple(
            load_skill(path, bundled=path.parent.parent.resolve() == shipped) for path in paths
        )
        if len({skill.name for skill in skills}) != len(skills):
            raise ValueError(f"Duplicate Skill names in {skills_dir}")
        return cls(tuple(sorted(skills, key=lambda skill: skill.name)))

    def pin_names(self) -> dict[str, SkillDefinition]:
        return {skill.name: skill for skill in self.skills}

    def label_names(self, settings: Settings | None) -> SkillLabelNames:
        return {
            name: (skill.name, skill.unavailable_reason(settings) if settings else None)
            for name, skill in self.pin_names().items()
        }

    def only(self, names: Iterable[str] | None) -> SkillRegistry:
        """The skills a project allows. None keeps every skill, including later installs."""
        if names is None:
            return self
        allowed = set(names)
        return SkillRegistry(tuple(skill for skill in self.skills if skill.name in allowed))

    def available_skills(self, settings: Settings) -> tuple[SkillDefinition, ...]:
        return tuple(skill for skill in self.skills if skill.unavailable_reason(settings) is None)

    def with_installed(self, installed: Iterable[bytes]) -> SkillRegistry:
        """Overlay installed SKILL.md documents. Invalid or colliding records are skipped."""
        reserved = self.pin_names()
        skills = {skill.name: skill for skill in self.skills}
        for content in installed:
            try:
                skill = parse_installed_skill(content)
            except ValueError as error:
                _LOG.warning("Skipping an installed skill (%s)", type(error).__name__)
                continue
            if skill.name in reserved or skill.name in skills:
                _LOG.warning("Skipping installed skill %s (name already in use)", skill.name)
                continue
            skills[skill.name] = skill
        return SkillRegistry(tuple(sorted(skills.values(), key=lambda skill: skill.name)))

    def validate_install(self, content: bytes) -> SkillDefinition:
        """Parse a candidate install. Bundled names stay reserved."""
        skill = parse_installed_skill(content)
        if skill.name in self.pin_names():
            raise FileExistsError(f"Skill '{skill.name}' already exists")
        return skill


class ToolGuidanceError(CodeExecutionError, ValueError):
    """Model-facing tool guidance that preserves ValueError for direct callers."""


def skill_read_tools(registry: SkillRegistry, settings: Settings, activity) -> list[dspy.Tool]:
    """Expose the admitted catalog as read-only data. Never load new host tools."""
    available = {s.name: s for s in registry.available_skills(settings)}
    if not available:
        return []

    def list_skills(offset: int = 0) -> list[dict]:
        """List permitted skill instructions, 20 per page. Use read_skill for the body."""
        if offset < 0:
            raise ToolGuidanceError("Invalid offset")
        return [
            {"name": s.name, "description": s.description[:300], "revision": s.revision}
            for s in list(available.values())[offset : offset + 20]
        ]

    def read_skill(name: str, offset: int = 0) -> dict:
        """Read instructions without enabling tools. Continue at next_offset if present."""
        skill = available.get(name)
        if skill is None or not 0 <= offset <= len(skill.body):
            raise ToolGuidanceError("Use a permitted skill name and valid offset")
        end = offset + 8000
        with activity.step("skill_context", skills=[name], tool="read_skill") as (row, _):
            activity.evidence(row, outputs={"Skill revision": skill.revision})
        return {
            "name": name,
            "revision": skill.revision,
            "body": skill.body[offset:end],
            "next_offset": end if end < len(skill.body) else None,
        }

    return [dspy.Tool(list_skills), dspy.Tool(read_skill)]


def explicit_skill_pins(
    registry: SkillRegistry, task: str, pins: Sequence[str] = ()
) -> tuple[str, ...]:
    """The picker/API and leading whitespace-delimited tokens are explicit pins."""
    names = [name.removeprefix("@") for name in pins]
    names.extend(leading_skill_pins(task, registry.pin_names()))
    return tuple(dict.fromkeys(names))


def pinned_skills_for_request(
    registry: SkillRegistry, pins: Sequence[str]
) -> tuple[SkillDefinition, ...]:
    known = registry.pin_names()
    names = tuple(dict.fromkeys(name.removeprefix("@") for name in pins))
    if unknown := set(names) - known.keys():
        raise ValueError(f"Unknown pinned Skills: {', '.join(sorted(unknown))}")
    return tuple(dict.fromkeys(known[name] for name in names))


_SKILL_PREVIEW_CHARS = 4000
_SKILL_DIR_NOTE = "run scripts directly, do not dump source/refs unless stuck"


class _ActiveSkills(str, dspy.SandboxSerializable):
    """Give DSPy whole sections to preview while the sandbox receives the full string."""

    _preview: str

    def __new__(cls, value: str, preview: str | None = None) -> Self:
        instance = super().__new__(cls, value)
        instance._preview = value if preview is None else preview
        return instance

    def sandbox_setup(self) -> str:
        return ""

    def to_sandbox(self) -> bytes:
        return self.encode("utf-8")

    def sandbox_assignment(self, var_name: str, data_expr: str) -> str:
        # DSPy reconstructs UTF-8 wire payloads as text before running the assignment.
        return f"{var_name} = {data_expr}"

    def rlm_preview(self, max_chars: int = _SKILL_PREVIEW_CHARS) -> str:
        return self._preview


def _section(skill: SkillDefinition, skill_dirs: Mapping[str, str]) -> str:
    folder, files = skill_dirs.get(skill.name), skill_support_files(skill)
    where = f"Skill dir: {folder} ({', '.join(sorted(files))}; {_SKILL_DIR_NOTE})\n"
    return f"## {skill.name}\n{where if folder and files else ''}{skill.body}"


def render_active_skills(
    skills: Sequence[SkillDefinition], *, skill_dirs: Mapping[str, str] | None = None
) -> str:
    if not skills:
        return ""
    sections = [_section(skill, skill_dirs or {}) for skill in skills]
    full_text = "\n\n".join(sections)
    if len(full_text) <= _SKILL_PREVIEW_CHARS:
        return _ActiveSkills(full_text)
    notice = "Read omitted skill bodies from the full active_skills string in bounded slices."
    preview, start = [notice], 0
    for skill, section in zip(skills, sections, strict=True):
        end = start + len(section)
        preview.append(
            f"## {skill.name}\nOmitted. Read active_skills[{start}:{end}] in bounded slices."
        )
        start = end + 2
    size = len("\n\n".join(preview))
    if size > _SKILL_PREVIEW_CHARS:
        return _ActiveSkills(full_text, f"{notice}\nFull length: {len(full_text)} characters.")
    for index, section in enumerate(sections, start=1):
        updated_size = size + len(section) - len(preview[index])
        if updated_size <= _SKILL_PREVIEW_CHARS:
            preview[index] = section
            size = updated_size
    return _ActiveSkills(full_text, "\n\n".join(preview))
