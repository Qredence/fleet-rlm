"""Read a Skill from its SKILL.md."""

import hashlib
import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Annotated

import yaml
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

from .definition import SkillDefinition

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


def read_installed_snapshot(path: Path | None) -> list[bytes]:
    """Read the JSON list of SKILL.md documents written by the optimization supervisor."""
    if path is None:
        return []
    documents = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(documents, list) or not all(isinstance(item, str) for item in documents):
        raise ValueError(f"{path}: expected a JSON list of SKILL.md documents")
    return [item.encode() for item in documents]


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
