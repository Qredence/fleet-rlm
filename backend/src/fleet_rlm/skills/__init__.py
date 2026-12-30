"""Skills: read them, choose them for a turn and put them in the model's input."""

from fleet_rlm.skills.definition import (
    SkillDefinition,
    bundled_skills_dir,
    host_tools_path,
    load_host_module,
    skill_support_files,
)
from fleet_rlm.skills.parse import MAX_SKILL_BYTES, load_skill, parse_installed_skill, parse_skill
from fleet_rlm.skills.registry import (
    SkillLabelNames,
    SkillRegistry,
    ToolGuidanceError,
    explicit_skill_pins,
    leading_skill_pins,
    pinned_skills_for_request,
    skill_read_tools,
)
from fleet_rlm.skills.render import render_active_skills
from fleet_rlm.skills.route import (
    DEFAULT_SELECTION_THRESHOLD,
    SkillCalibration,
    SkillRouter,
    SkillSelection,
    build_selection,
    build_skill_selector,
    format_selector_task,
    load_host_tools,
    select_skills,
    select_skills_async,
    skill_calibration_applies,
    unavailable_skill_selection,
)
