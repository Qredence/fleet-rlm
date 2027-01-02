"""Put the active Skills in the model's input."""

from collections.abc import Mapping, Sequence
from typing import Self

import dspy

from fleet_rlm.skills.definition import SkillDefinition, skill_support_files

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
