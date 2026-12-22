"""The Skills a workspace can use, and how a request names them."""

import logging
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import dspy

from ..config import Settings
from .definition import SkillDefinition, bundled_skills_dir
from .parse import load_skill, parse_installed_skill, read_installed_snapshot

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
    def load(cls, skills_dir: Path, *, fallback_to_bundled: bool = False) -> "SkillRegistry":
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

    @classmethod
    def discover(cls, settings: Settings) -> "SkillRegistry":
        """Bundled skills plus the installed-skill snapshot handed to an offline worker."""
        registry = cls.load(settings.skills_dir, fallback_to_bundled=True)
        return registry.with_installed(read_installed_snapshot(settings.installed_skills_file))

    def pin_names(self) -> dict[str, SkillDefinition]:
        return {skill.name: skill for skill in self.skills}

    def label_names(self, settings: Settings | None) -> SkillLabelNames:
        return {
            name: (skill.name, skill.unavailable_reason(settings) if settings else None)
            for name, skill in self.pin_names().items()
        }

    def only(self, names: Iterable[str] | None) -> "SkillRegistry":
        """The skills a project allows. None keeps every skill, including later installs."""
        if names is None:
            return self
        allowed = set(names)
        return SkillRegistry(tuple(skill for skill in self.skills if skill.name in allowed))

    def available_skills(self, settings: Settings) -> tuple[SkillDefinition, ...]:
        return tuple(skill for skill in self.skills if skill.unavailable_reason(settings) is None)

    def with_installed(self, installed: Iterable[bytes]) -> "SkillRegistry":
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


def skill_read_tools(registry: SkillRegistry, settings: Settings, activity) -> list[dspy.Tool]:
    """Expose the admitted catalog as read-only data. Never load new host tools."""
    available = {s.name: s for s in registry.available_skills(settings)}
    if not available:
        return []
    protected: set[str] = set()

    def list_skills(offset: int = 0) -> list[dict]:
        """List permitted skill instructions, 20 per page. Use read_skill for the body."""
        if offset < 0:
            raise ValueError("Invalid offset")
        return [
            {"name": s.name, "description": s.description[:300], "revision": s.revision}
            for s in list(available.values())[offset : offset + 20]
        ]

    def read_skill(name: str, offset: int = 0) -> dict:
        """Read instructions without enabling tools. Continue at next_offset if present."""
        skill = available.get(name)
        if skill is None or not 0 <= offset <= len(skill.body):
            raise ValueError("Use a permitted skill name and valid offset")
        if name not in protected:
            activity.protect_text(skill.body)
            protected.add(name)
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
