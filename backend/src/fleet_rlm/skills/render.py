"""Put the active Skills in the model's input."""

import re
from collections.abc import Collection, Mapping, Sequence
from typing import Self

import dspy

from .definition import SkillDefinition, skill_support_files

_SKILL_PREVIEW_CHARS = 4000
_SKILL_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


class _ActiveSkills(str, dspy.SandboxSerializable):
    """Give DSPy whole sections to preview while the sandbox receives the full string."""

    _preview: str
    _named_spans: tuple[tuple[str, int, int], ...]

    def __new__(
        cls,
        value: str,
        preview: str | None = None,
        named_spans: Sequence[tuple[str, int, int]] = (),
    ) -> Self:
        instance = super().__new__(cls, value)
        instance._preview = value if preview is None else preview
        instance._named_spans = tuple(named_spans)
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


_SKILL_DIR_NOTE = "run scripts directly, do not dump source/refs unless stuck"


def _skill_dir_line(skill: SkillDefinition, skill_dirs: Mapping[str, str] | None) -> str:
    skill_dir = skill_dirs.get(skill.name) if skill_dirs else None
    if not skill_dir:
        return ""
    files = skill_support_files(skill)
    if not files:
        return ""
    return f"Skill dir: {skill_dir} ({', '.join(sorted(files))}; {_SKILL_DIR_NOTE})\n"


def _render_skill_section(
    skill: SkillDefinition,
    skill_dirs: Mapping[str, str] | None,
) -> str:
    return f"## {skill.name}\n{_skill_dir_line(skill, skill_dirs)}{skill.body}"


def _split_named_sections(
    text: str,
    known_names: Collection[str] = (),
) -> list[tuple[str, int, int]]:
    """Return `(name, start, end)` slices for top-level `## <name>` sections."""
    starts: list[tuple[str, int]] = []
    pos = 0
    for line in text.splitlines(keepends=True):
        if line.startswith("## "):
            name = line[3:].strip()
            if name and (name in known_names or bool(_SKILL_NAME_RE.fullmatch(name))):
                starts.append((name, pos))
        pos += len(line)
    spans: list[tuple[str, int, int]] = []
    for idx, (name, start) in enumerate(starts):
        end = starts[idx + 1][1] if idx + 1 < len(starts) else len(text)
        # Exclude trailing separator blank lines so slice offsets match section content.
        while end > start and text[end - 1] == "\n":
            end -= 1
        spans.append((name, start, end))
    return spans


def _build_active_skills(
    full_text: str,
    named_spans: Sequence[tuple[str, int, int]],
) -> str:
    if len(full_text) <= _SKILL_PREVIEW_CHARS or not named_spans:
        return _ActiveSkills(full_text, named_spans=named_spans)
    notice = "Read omitted skill bodies from the full active_skills string in bounded slices."
    preview = [notice]
    for name, start, end in named_spans:
        preview.append(f"## {name}\nOmitted. Read active_skills[{start}:{end}] in bounded slices.")
    size = len("\n\n".join(preview))
    if size > _SKILL_PREVIEW_CHARS:
        return _ActiveSkills(
            full_text,
            f"{notice}\nFull length: {len(full_text)} characters.",
            named_spans=named_spans,
        )
    for index, (_name, start, end) in enumerate(named_spans, start=1):
        section = full_text[start:end]
        updated_size = size + len(section) - len(preview[index])
        if updated_size <= _SKILL_PREVIEW_CHARS:
            preview[index] = section
            size = updated_size
    return _ActiveSkills(full_text, "\n\n".join(preview), named_spans=named_spans)


def inject_skill_dirs(
    active_skills: str,
    skills: Sequence[SkillDefinition],
    skill_dirs: Mapping[str, str],
) -> str:
    """Attach Skill dir lines to existing skill sections without replacing custom bodies."""
    if not active_skills:
        return render_active_skills(skills, skill_dirs=skill_dirs)
    updated = str(active_skills)
    spans = list(active_skills._named_spans) if isinstance(active_skills, _ActiveSkills) else []
    for skill in skills:
        dir_line = _skill_dir_line(skill, skill_dirs)
        if not dir_line:
            continue
        heading = f"## {skill.name}\n"
        start = updated.find(heading)
        if start == -1:
            continue
        if start > 0 and updated[start - 1] != "\n":
            continue
        after_heading = start + len(heading)
        if updated.startswith("Skill dir: ", after_heading):
            line_end = updated.find("\n", after_heading)
            replace_end = len(updated) if line_end == -1 else line_end + 1
            updated = updated[:after_heading] + dir_line + updated[replace_end:]
        else:
            replace_end = after_heading
            updated = updated[:after_heading] + dir_line + updated[after_heading:]
        delta = len(dir_line) - (replace_end - after_heading)
        if spans and delta:
            spans = [
                (name, s + delta, e + delta)
                if s > after_heading
                else (name, s, e + delta)
                if s < after_heading <= e
                else (name, s, e)
                for name, s, e in spans
            ]
    if isinstance(active_skills, _ActiveSkills):
        return _build_active_skills(
            updated, spans or _split_named_sections(updated, {s.name for s in skills})
        )
    return updated


def render_active_skills(
    skills: Sequence[SkillDefinition],
    *,
    skill_dirs: Mapping[str, str] | None = None,
) -> str:
    if not skills:
        return ""
    sections = [_render_skill_section(skill, skill_dirs) for skill in skills]
    full_text = "\n\n".join(sections)
    named_spans: list[tuple[str, int, int]] = []
    offset = 0
    for skill, section in zip(skills, sections, strict=True):
        end = offset + len(section)
        named_spans.append((skill.name, offset, end))
        offset = end + 2
    return _build_active_skills(full_text, named_spans)
