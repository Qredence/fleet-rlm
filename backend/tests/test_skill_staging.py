"""Tests for bundled skill support file discovery, staging, and progressive-disclosure wiring."""

import asyncio
import os
import re
import shutil
import stat
import sys
from contextlib import asynccontextmanager, contextmanager, nullcontext
from itertools import combinations
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import dspy
import pytest

from fleet_rlm import agent, datasets, skill_revision_eval, skills, workspace_files
from fleet_rlm.config import Settings
from fleet_rlm.http.turn import execution as turn_module
from fleet_rlm.interpreter import SandboxStartupError
from fleet_rlm.opt_runner import ActiveArtifacts
from fleet_rlm.optimize import offline as offline_module
from fleet_rlm.optimize import rlm_cases


def _test_settings(skills_dir: Path) -> Settings:
    return Settings(
        _env_file=None,
        database_url="postgresql://user:pass@localhost/fleet_test",
        database_direct_url="postgresql://user:pass@localhost/fleet_test",
        daytona_api_key="test-daytona-key",
        llm_model="openai/gpt-4o-mini",
        sub_llm_model="openai/gpt-4o-mini",
        llm_api_key="test-llm-key",
        skills_dir=skills_dir,
        daytona_exec_timeout_seconds=30,
        rlm_max_llm_calls=4,
        rlm_max_iters=3,
        rlm_max_output_chars=1000,
    )


def _make_skill_md(name: str, body: str = "Follow the bundled instructions.") -> bytes:
    return f"---\nname: {name}\ndescription: Demo skill {name}.\n---\n{body}\n".encode()


def _unlock_tree(root: Path) -> None:
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        os.chmod(dirpath, stat.S_IRWXU)
        for entry in (*dirnames, *filenames):
            path = Path(dirpath) / entry
            if not path.is_symlink():
                os.chmod(path, stat.S_IRWXU)


class _SkillStageSandbox:
    """Mock Daytona sandbox executing real probe/prepare/chmod against tmp_path."""

    def __init__(self) -> None:
        self.id = "skill-stage-sandbox"
        self.process = self
        self.fs = self
        self.commands: list[list[str]] = []
        self.writes: list[tuple[str, bytes, bool]] = []
        self.write_errors: tuple[str, ...] = ()

    async def write_many(self, files: dict[str, bytes], *, atomic: bool = False):
        assert atomic is True
        for path, data in files.items():
            self.writes.append((path, bytes(data), atomic))
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_bytes(data)
        return SimpleNamespace(errors=self.write_errors)

    async def run(self, *, argv: list[str], timeout: int, execution_timeout: int):
        self.commands.append(list(argv))
        if argv[0] == "python":
            executable = [sys.executable, *argv[1:]]
        elif argv[0] == "chmod":
            chmod_bin = shutil.which("chmod") or "/bin/chmod"
            executable = [chmod_bin, *argv[1:]]
        else:
            raise AssertionError(f"Unexpected sandbox command: {argv!r}")
        proc = await asyncio.create_subprocess_exec(
            *executable,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        return SimpleNamespace(
            exit_code=proc.returncode,
            stdout=stdout.decode("utf-8"),
            stderr=stderr.decode("utf-8"),
        )


def _create_bundled_demo_skill(
    root: Path,
    name: str = "demo-skill",
    *,
    body: str = "Use bundled helpers.",
    scripts: dict[str, bytes] | None = None,
    references: dict[str, bytes] | None = None,
) -> skills.SkillDefinition:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_bytes(_make_skill_md(name, body))
    for rel, content in (scripts or {}).items():
        path = skill_dir / "scripts" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    for rel, content in (references or {}).items():
        path = skill_dir / "references" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    registry = skills.SkillRegistry.load(root)
    return registry.pin_names()[name]


def test_pin_names_excludes_legacy_spreadsheet_audit_alias() -> None:
    registry = skills.SkillRegistry.load(skills.bundled_skills_dir())
    pins = registry.pin_names()
    assert "xlsx" in pins
    assert "spreadsheet-audit" not in pins

    labels = registry.label_names(Settings.model_construct())
    assert "xlsx" in labels
    assert "spreadsheet-audit" not in labels

    with pytest.raises(ValueError, match="spreadsheet-audit"):
        skills.pinned_skills_for_request(registry, ["spreadsheet-audit"])


def test_skill_support_files_filters_exclusions_and_ignores_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_registry = skills.SkillRegistry.load(skills.bundled_skills_dir())
    web_support = skills.skill_support_files(real_registry.pin_names()["web-research"])
    assert "scripts/host_tools.py" not in web_support
    assert list(web_support) == ["references/research_protocol.md"]

    bundled_root = tmp_path / "bundled"
    skill = _create_bundled_demo_skill(
        bundled_root,
        "demo-skill",
        scripts={
            "recalc.py": b"print('recalc')\n",
            "nested/check.py": b"print('check')\n",
            "host_tools.py": b"SECRET_HOST = True\n",
            "__pycache__/recalc.cpython-313.pyc": b"\x00pyc",
            "stale.pyc": b"\x00pyc",
            "stale.pyo": b"\x00pyo",
            ".env": b"TOKEN=secret\n",
            ".hidden/leak.py": b"print('hidden')\n",
        },
        references={
            "recipes.md": b"# Recipes\n",
            "sub/guide.md": b"# Guide\n",
            ".DS_Store": b"junk",
        },
    )
    outside = tmp_path / "outside.py"
    outside.write_bytes(b"print('outside')\n")
    (bundled_root / "demo-skill" / "scripts" / "symlink.py").symlink_to(outside)
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "leak.md").write_bytes(b"leak")
    (bundled_root / "demo-skill" / "references" / "linked_dir").symlink_to(outside_dir)

    monkeypatch.setattr(skills.definition, "bundled", lambda *_: bundled_root)

    support = skills.skill_support_files(skill)
    assert list(support) == [
        "references/recipes.md",
        "references/sub/guide.md",
        "scripts/nested/check.py",
        "scripts/recalc.py",
    ]
    assert support["scripts/recalc.py"] == b"print('recalc')\n"
    assert support["references/recipes.md"] == b"# Recipes\n"

    digest_a = skills.skill_support_digest(support)
    digest_reordered = skills.skill_support_digest(dict(reversed(list(support.items()))))
    assert digest_a == digest_reordered
    assert digest_a != skills.skill_support_digest({**support, "scripts/recalc.py": b"changed"})

    installed = skills.parse_installed_skill(_make_skill_md("demo-skill", "Installed body."))
    assert skills.skill_support_files(installed) == {}

    other_root = tmp_path / "other"
    other_skill = _create_bundled_demo_skill(
        other_root,
        "demo-skill",
        scripts={"recalc.py": b"print('other')\n"},
    )
    assert skills.skill_support_files(other_skill) == {}


def test_render_active_skills_header_injection_and_preview_logic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert skills.render._SKILL_PREVIEW_CHARS == 4000

    bundled_root = tmp_path / "bundled"
    monkeypatch.setattr(skills.definition, "bundled", lambda *_: bundled_root)
    with_files = _create_bundled_demo_skill(
        bundled_root,
        "alpha",
        body="Alpha body.",
        scripts={"recalc.py": b"x = 1\n"},
        references={"recipes.md": b"# Recipes\n"},
    )
    without_files = _create_bundled_demo_skill(bundled_root, "beta", body="Beta body.")

    plain = skills.render_active_skills([with_files, without_files])
    assert plain == "## alpha\nAlpha body.\n\n## beta\nBeta body."

    rendered = skills.render_active_skills(
        [with_files, without_files],
        skill_dirs={"alpha": "/opt/skills/alpha", "beta": "/opt/skills/beta"},
    )
    assert rendered == (
        "## alpha\n"
        "Skill dir: /opt/skills/alpha (references/recipes.md, scripts/recalc.py; "
        "run scripts directly, do not dump source/refs unless stuck)\n"
        "Alpha body.\n\n"
        "## beta\n"
        "Beta body."
    )

    large_skill = _create_bundled_demo_skill(
        bundled_root,
        "large-alpha",
        body="A" * 4500,
        scripts={"tool.py": b"pass\n"},
    )
    long_rendered = skills.render_active_skills(
        [large_skill, without_files],
        skill_dirs={"large-alpha": "/opt/skills/large-alpha"},
    )
    expected_large_header = (
        "Skill dir: /opt/skills/large-alpha (scripts/tool.py; "
        "run scripts directly, do not dump source/refs unless stuck)\n"
    )
    assert isinstance(long_rendered, skills.render._ActiveSkills)
    assert expected_large_header in long_rendered
    preview = long_rendered.rlm_preview()
    assert len(preview) <= 4000
    assert "## beta\nBeta body." in preview
    match = re.search(r"active_skills\[(\d+):(\d+)\]", preview)
    assert match is not None
    start, end = int(match.group(1)), int(match.group(2))
    sliced = long_rendered[start:end]
    assert sliced.startswith(f"## large-alpha\n{expected_large_header}")
    assert sliced.endswith("A" * 50)


def test_all_bundled_skill_pairs_fit_preview_budget_without_omission() -> None:
    registry = skills.SkillRegistry.load(skills.bundled_skills_dir())
    bundled = tuple(registry.pin_names().values())
    assert len(bundled) == 11

    skill_dirs = {
        skill.name: f"{workspace_files.staging.STAGED_SKILLS_ROOT}/{skill.name}"
        for skill in bundled
    }
    for first, second in combinations(bundled, 2):
        rendered = skills.render_active_skills([first, second], skill_dirs=skill_dirs)
        assert isinstance(rendered, skills.render._ActiveSkills)
        assert len(rendered) <= skills.render._SKILL_PREVIEW_CHARS, (
            f"Pair ({first.name}, {second.name}) exceeded "
            f"{skills.render._SKILL_PREVIEW_CHARS} chars: {len(rendered)}"
        )
        preview = rendered.rlm_preview()
        assert preview == rendered
        assert "Omitted." not in preview


async def test_stage_bundled_skill_files_fast_path_fallback_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled_root = tmp_path / "bundled"
    opt_root = tmp_path / "opt-skills"
    staged_root = tmp_path / "tmp-skills"
    monkeypatch.setattr(skills.definition, "bundled", lambda *_: bundled_root)
    monkeypatch.setattr(workspace_files.staging, "OPT_SKILLS_ROOT", str(opt_root))
    monkeypatch.setattr(workspace_files.staging, "STAGED_SKILLS_ROOT", str(staged_root))

    empty_skill = _create_bundled_demo_skill(bundled_root, "plain-skill")
    installed_skill = skills.parse_installed_skill(_make_skill_md("custom-skill"))
    sandbox = _SkillStageSandbox()

    try:
        # 1. No support files -> zero sandbox calls.
        assert (
            await workspace_files.stage_bundled_skill_files(
                sandbox, [empty_skill, installed_skill], timeout=10
            )
            == {}
        )
        assert sandbox.commands == []
        assert sandbox.writes == []

        # 2. Fast path: exact match under /opt/skills/<name> -> 0 uploads, 1 probe command.
        demo = _create_bundled_demo_skill(
            bundled_root,
            "demo-skill",
            scripts={"recalc.py": b"print(1)\n"},
            references={"recipes.md": b"# Recipes\n"},
        )
        opt_demo = opt_root / "demo-skill"
        (opt_demo / "scripts" / "__pycache__").mkdir(parents=True)
        (opt_demo / "references").mkdir(parents=True)
        (opt_demo / "SKILL.md").write_bytes(_make_skill_md("demo-skill"))
        (opt_demo / "scripts" / "recalc.py").write_bytes(b"print(1)\n")
        (opt_demo / "scripts" / "__pycache__" / "recalc.cpython-313.pyc").write_bytes(b"pyc")
        (opt_demo / "references" / "recipes.md").write_bytes(b"# Recipes\n")

        dirs = await workspace_files.stage_bundled_skill_files(sandbox, [demo], timeout=10)
        assert dirs == {"demo-skill": f"{opt_root}/demo-skill"}
        assert len(sandbox.commands) == 1
        assert sandbox.writes == []

        # 3. Stale or polluted /opt/skills (e.g. host_tools.py leaked) -> fallback upload + chmod.
        (opt_demo / "scripts" / "host_tools.py").write_bytes(b"host_only = True\n")
        sandbox.commands.clear()
        sandbox.writes.clear()

        dirs = await workspace_files.stage_bundled_skill_files(sandbox, [demo], timeout=10)
        expected_staged = staged_root / "demo-skill"
        assert dirs == {"demo-skill": str(expected_staged)}
        assert not str(expected_staged).startswith("/workspace/files")
        assert not str(expected_staged).startswith("/workspace/artifacts")

        written_paths = [path for path, _, _ in sandbox.writes]
        assert written_paths == [
            f"{expected_staged}/references/recipes.md",
            f"{expected_staged}/scripts/recalc.py",
        ]
        assert (expected_staged / "scripts" / "recalc.py").read_bytes() == b"print(1)\n"
        assert (expected_staged / "references" / "recipes.md").read_bytes() == b"# Recipes\n"
        assert not (expected_staged / "scripts" / "host_tools.py").exists()
        assert ["chmod", "-R", "a-w", str(expected_staged)] in sandbox.commands
        assert (expected_staged / "scripts" / "recalc.py").stat().st_mode & 0o222 == 0
        assert expected_staged.stat().st_mode & 0o222 == 0

        # 4. Second-turn cache hit under /tmp/fleet-skills -> 0 re-uploads, 1 probe command.
        sandbox.commands.clear()
        sandbox.writes.clear()
        dirs = await workspace_files.stage_bundled_skill_files(sandbox, [demo], timeout=10)
        assert dirs == {"demo-skill": str(expected_staged)}
        assert len(sandbox.commands) == 1
        assert sandbox.writes == []

        # 5. Host update invalidates read-only /tmp/fleet-skills cache and re-stages cleanly.
        (bundled_root / "demo-skill" / "scripts" / "recalc.py").write_bytes(b"print(2)\n")
        sandbox.commands.clear()
        sandbox.writes.clear()
        dirs = await workspace_files.stage_bundled_skill_files(sandbox, [demo], timeout=10)
        assert dirs == {"demo-skill": str(expected_staged)}
        assert (expected_staged / "scripts" / "recalc.py").read_bytes() == b"print(2)\n"
        assert (expected_staged / "scripts" / "recalc.py").stat().st_mode & 0o222 == 0

        # 6. Writable /tmp/fleet-skills cache entry is rejected and restaged read-only.
        _unlock_tree(expected_staged)
        sandbox.commands.clear()
        sandbox.writes.clear()
        dirs = await workspace_files.stage_bundled_skill_files(sandbox, [demo], timeout=10)
        assert dirs == {"demo-skill": str(expected_staged)}
        assert sandbox.writes
        assert (expected_staged / "scripts" / "recalc.py").stat().st_mode & 0o222 == 0

        # A partly written Skill never counts as staged.
        _unlock_tree(expected_staged)
        sandbox.write_errors = ("scripts/recalc.py: disk full",)
        with pytest.raises(SandboxStartupError, match="write every file"):
            await workspace_files.stage_bundled_skill_files(sandbox, [demo], timeout=10)
        sandbox.write_errors = ()
        assert expected_staged.stat().st_mode & 0o222
        dirs = await workspace_files.stage_bundled_skill_files(sandbox, [demo], timeout=10)
        assert dirs == {"demo-skill": str(expected_staged)}
        assert expected_staged.stat().st_mode & 0o222 == 0

        # 7. Symlinked staging root is rejected before cache hits so all skills stay valid.
        other = _create_bundled_demo_skill(
            bundled_root,
            "other-skill",
            scripts={"helper.py": b"print(9)\n"},
        )
        real_cache = tmp_path / "symlink-cache"
        real_cache.mkdir()
        _unlock_tree(staged_root)
        shutil.move(str(expected_staged), str(real_cache / "demo-skill"))
        shutil.rmtree(staged_root)
        staged_root.symlink_to(real_cache)
        sandbox.commands.clear()
        sandbox.writes.clear()
        dirs = await workspace_files.stage_bundled_skill_files(sandbox, [demo, other], timeout=10)
        assert dirs == {
            "demo-skill": str(staged_root / "demo-skill"),
            "other-skill": str(staged_root / "other-skill"),
        }
        assert not staged_root.is_symlink() and staged_root.is_dir()
        assert (staged_root / "demo-skill" / "scripts" / "recalc.py").is_file()
        assert (staged_root / "other-skill" / "scripts" / "helper.py").is_file()

        # 8. Stale symlink and stale regular file at staged target are replaced safely.
        _unlock_tree(expected_staged)
        shutil.rmtree(expected_staged)
        outside_dir = tmp_path / "outside-target"
        outside_dir.mkdir()
        canary = outside_dir / "canary.txt"
        canary.write_text("keep", encoding="utf-8")
        expected_staged.symlink_to(outside_dir)
        dirs = await workspace_files.stage_bundled_skill_files(sandbox, [demo], timeout=10)
        assert dirs == {"demo-skill": str(expected_staged)}
        assert not expected_staged.is_symlink() and expected_staged.is_dir()
        assert canary.read_text(encoding="utf-8") == "keep"
        assert (expected_staged / "scripts" / "recalc.py").read_bytes() == b"print(2)\n"

        _unlock_tree(expected_staged)
        shutil.rmtree(expected_staged)
        expected_staged.write_text("stale file", encoding="utf-8")
        dirs = await workspace_files.stage_bundled_skill_files(sandbox, [demo], timeout=10)
        assert dirs == {"demo-skill": str(expected_staged)}
        assert expected_staged.is_dir()
        assert (expected_staged / "scripts" / "recalc.py").read_bytes() == b"print(2)\n"
    finally:
        _unlock_tree(staged_root)
        _unlock_tree(opt_root)


def test_workspace_case_provenance_and_offline_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled_root = tmp_path / "bundled"
    monkeypatch.setattr(skills.definition, "bundled", lambda *_: bundled_root)
    demo = _create_bundled_demo_skill(
        bundled_root,
        "demo-skill",
        body="Use recalc.",
        scripts={"recalc.py": b"v = 1\n"},
    )
    settings = _test_settings(bundled_root)
    selection = skills.SkillSelection(
        active_skills=(demo,),
        scores=MappingProxyType({"demo-skill": 1.0}),
        allowed_tools=(),
        pins=("demo-skill",),
    )
    lm = dspy.LM("openai/gpt-4o-mini", api_key="test")
    workspace = agent.Workspace(
        settings,
        inputs=agent.WorkspaceInputs(task="Run demo", files_manifest=[], memories=[]),
        root_lm=lm,
        sub_lm=lm,
        run_id="run-1",
        emit=AsyncMock(),
        interpreter_factory=lambda **_kwargs: SimpleNamespace(abort=AsyncMock()),
        selection=selection,
        skill_dirs={"demo-skill": "/opt/skills/demo-skill"},
    )
    expected_demo_section = (
        "Skill dir: /opt/skills/demo-skill (scripts/recalc.py; "
        "run scripts directly, do not dump source/refs unless stuck)\nUse recalc."
    )
    assert expected_demo_section in workspace.active_skills

    example = dspy.Example(
        case_id="case-1",
        task="Run demo",
        files_manifest=[],
        memories=[],
        active_skills=skills.render_active_skills([demo]),
        prior_turns=[],
        project_instructions="",
        skill_names=["demo-skill"],
    ).with_inputs("task", "files_manifest", "memories", "active_skills", "prior_turns")
    assert datasets.CaseSpec(case_id="empty").skill_names == ()
    specs, _ = rlm_cases.build_case_specs([example])
    assert specs["case-1"].skill_names == ("demo-skill",)

    prov_before = rlm_cases.dataset_provenance([example], {"train": [example]}, specs)
    assert "case-1" in prov_before["skill_support_sha256"]

    (bundled_root / "demo-skill" / "scripts" / "recalc.py").write_bytes(b"v = 2\n")
    prov_after = rlm_cases.dataset_provenance([example], {"train": [example]}, specs)
    assert (
        prov_after["skill_support_sha256"]["case-1"]
        != prov_before["skill_support_sha256"]["case-1"]
    )
    assert prov_after["dataset_sha256"] != prov_before["dataset_sha256"]

    # OfflineWorkspaceProgram stages bundled skill files and re-renders active_skills.
    seen_active_skills: list[str] = []

    async def fake_stage_files(_sandbox, _files, *, timeout):
        return []

    async def fake_stage_skills(_sandbox, active, *, timeout):
        assert [s.name for s in active] == ["demo-skill"]
        return {"demo-skill": "/opt/skills/demo-skill"}

    async def fake_collect(_sandbox, _paths, *, settings):
        return {}

    slot = SimpleNamespace(sandbox=object(), factory=lambda **_kwargs: None)
    pool = SimpleNamespace(checkout=lambda: nullcontext(slot), run_coro=asyncio.run)
    monkeypatch.setattr(workspace_files, "stage_workspace_bytes", fake_stage_files)
    monkeypatch.setattr(workspace_files, "stage_bundled_skill_files", fake_stage_skills)
    monkeypatch.setattr(workspace_files, "collect_workspace_artifacts", fake_collect)

    program = offline_module.OfflineWorkspaceProgram(
        settings,
        sub_lm=lm,
        pool=pool,
        case_specs=specs,
    )

    def fake_rlm_forward(**kwargs):
        seen_active_skills.append(str(kwargs["active_skills"]))
        return dspy.Prediction(answer="ok", artifact_paths=[], trajectory=[])

    monkeypatch.setattr(program.rlm, "forward", fake_rlm_forward)
    pred = program(task="Run demo", active_skills=example.active_skills, case_id="case-1")
    assert pred.answer == "ok"
    assert len(seen_active_skills) == 1
    assert expected_demo_section in seen_active_skills[0]

    # Partially unresolved skill_names must still stage resolved skills without dropping text.
    mixed_spec = datasets.CaseSpec(
        case_id="case-mixed",
        skill_names=("demo-skill", "missing-skill"),
    )
    mixed_program = offline_module.OfflineWorkspaceProgram(
        settings,
        sub_lm=lm,
        pool=pool,
        case_specs={"case-mixed": mixed_spec},
    )
    mixed_active = "## demo-skill\nUse recalc.\n\n## missing-skill\nCustom body."
    staged_names: list[list[str]] = []

    async def record_stage_skills(_sandbox, active, *, timeout):
        staged_names.append([s.name for s in active])
        return {"demo-skill": "/opt/skills/demo-skill"}

    monkeypatch.setattr(workspace_files, "stage_bundled_skill_files", record_stage_skills)
    preserved = mixed_program._stage_case_skills(slot, mixed_spec, mixed_active)
    assert staged_names == [["demo-skill"]]
    assert preserved == mixed_active

    # settings.skills_dir override without support files must not be replaced by bundled copy.
    override_dir = tmp_path / "override-skills"
    _create_bundled_demo_skill(override_dir, "demo-skill", body="Override body.")
    override_spec = datasets.CaseSpec(case_id="case-override", skill_names=("demo-skill",))
    override_program = offline_module.OfflineWorkspaceProgram(
        _test_settings(override_dir),
        sub_lm=lm,
        pool=pool,
        case_specs={"case-override": override_spec},
    )
    override_active = "## demo-skill\nOverride body."
    staged_names.clear()

    async def empty_stage_skills(_sandbox, active, *, timeout):
        staged_names.append([s.name for s in active])
        return {}

    monkeypatch.setattr(workspace_files, "stage_bundled_skill_files", empty_stage_skills)
    monkeypatch.setattr(override_program.rlm, "forward", fake_rlm_forward)
    assert override_program._stage_case_skills(slot, override_spec, override_active) == (
        override_active
    )
    assert staged_names == [["demo-skill"]]

    # Explicit active_skills body differing from registry is preserved while Skill dir is injected.
    candidate_active = skills.render._ActiveSkills("## demo-skill\nCandidate instruction body.")
    monkeypatch.setattr(workspace_files, "stage_bundled_skill_files", record_stage_skills)
    seen_active_skills.clear()
    pred = program(task="Run demo", active_skills=candidate_active, case_id="case-1")
    assert pred.answer == "ok"
    assert len(seen_active_skills) == 1
    assert "Candidate instruction body." in seen_active_skills[0]
    assert "Use recalc." not in seen_active_skills[0]
    assert "Skill dir: /opt/skills/demo-skill" in seen_active_skills[0]

    # Oversized _ActiveSkills retains section-aware rlm_preview() after directory injection.
    long_active = skills.render._ActiveSkills(
        "## demo-skill\n## Workflow\n" + ("x" * 2500) + "\n\n## second-skill\n" + ("y" * 2500)
    )
    injected = skills.inject_skill_dirs(
        long_active, [demo], {"demo-skill": "/opt/skills/demo-skill"}
    )
    assert isinstance(injected, skills.render._ActiveSkills)
    preview = injected.rlm_preview()
    assert "Skill dir: /opt/skills/demo-skill" in preview
    assert "## Workflow\nOmitted." not in preview
    assert "## second-skill\nOmitted. Read active_skills[" in preview
    assert "Skill dir: /opt/skills/demo-skill" in injected

    # Rendered _ActiveSkills keeps top-level spans across inject_skill_dirs with ## headings.
    detailed_demo = skills.SkillDefinition(
        name=demo.name,
        description=demo.description,
        body="## Details\n" + ("x" * 2500),
        path=demo.path,
    )
    second_skill = skills.SkillDefinition(
        name="second-skill",
        description="Second.",
        body="y" * 2500,
        path=demo.path,
    )
    rendered_active = skills.render_active_skills([detailed_demo, second_skill])
    rendered_injected = skills.inject_skill_dirs(
        rendered_active, [detailed_demo, second_skill], {"demo-skill": "/opt/skills/demo-skill"}
    )
    assert isinstance(rendered_injected, skills.render._ActiveSkills)
    rendered_preview = rendered_injected.rlm_preview()
    assert "Skill dir: /opt/skills/demo-skill" in rendered_preview
    assert "## Details\nOmitted." not in rendered_preview
    assert "## second-skill\nOmitted. Read active_skills[" in rendered_preview


async def test_turn_execution_and_skill_revision_eval_pass_skill_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled_root = tmp_path / "bundled"
    monkeypatch.setattr(skills.definition, "bundled", lambda *_: bundled_root)
    demo = _create_bundled_demo_skill(
        bundled_root,
        "skill-creator",
        body="Create skills.",
        scripts={"check.py": b"pass\n"},
    )
    settings = _test_settings(bundled_root)
    selection = skills.SkillSelection(
        active_skills=(demo,),
        scores=MappingProxyType({"skill-creator": 1.0}),
        allowed_tools=(),
        pins=("skill-creator",),
        automatic_available=True,
    )

    # 1. TurnExecution.invoke stages skills inside fleet.skills.stage span and passes skill_dirs.
    spans: list[str] = []

    @contextmanager
    def record_span(name: str, **_kwargs):
        spans.append(name)
        yield None

    captured_workspaces: list[agent.Workspace] = []

    async def fake_run_workspace(ws: agent.Workspace):
        captured_workspaces.append(ws)
        return dspy.Prediction(answer="done", artifact_paths=[])

    stage_mock = AsyncMock(return_value={"skill-creator": "/opt/skills/skill-creator"})
    lm = dspy.LM("openai/gpt-4o-mini", api_key="test")
    monkeypatch.setattr(turn_module, "workspace_span", record_span)
    monkeypatch.setattr(workspace_files, "stage_bundled_skill_files", stage_mock)
    monkeypatch.setattr(turn_module, "make_interpreter_factory", lambda *_a, **_kw: Mock())
    monkeypatch.setattr(turn_module, "chat_model", AsyncMock(return_value=(lm, "test")))
    monkeypatch.setattr(turn_module, "workspace_sub_lm", AsyncMock(return_value=lm))
    monkeypatch.setattr(turn_module, "session_tools", lambda *_a, **_kw: [])
    monkeypatch.setattr(turn_module, "skill_read_tools", lambda *_a, **_kw: [])
    monkeypatch.setattr(turn_module, "load_host_tools", lambda *_a, **_kw: {})
    monkeypatch.setattr(agent, "run_workspace_task", fake_run_workspace)

    fake_turn = SimpleNamespace(
        run_id=uuid4(),
        session_id=uuid4(),
        prompt="Create a skill",
        deadline=1e12,
        project_policy=None,
        skills=skills.SkillRegistry((demo,)),
    )
    fake_runtime = SimpleNamespace(
        sessionmaker=Mock(),
        settings=settings,
        skills=skills.SkillRegistry((demo,)),
    )
    execution = turn_module.TurnExecution(
        request=Mock(),
        runtime=fake_runtime,
        turn=fake_turn,
        queue=asyncio.Queue(),
        background=Mock(),
        trace=None,
    )
    prepared = turn_module._Prepared(
        active=ActiveArtifacts(settings, None),
        session=SimpleNamespace(model_override=None, reasoning_override=None),
        prior_turns=[],
        sandbox=SimpleNamespace(id="sbx-1"),
        files=[],
    )
    routed = turn_module._Routed([], selection, [], [], [])

    await execution.invoke(prepared, routed, SimpleNamespace())
    assert "fleet.skills.stage" in spans
    stage_mock.assert_awaited_once_with(
        prepared.sandbox,
        selection.active_skills,
        timeout=settings.daytona_exec_timeout_seconds,
    )
    assert captured_workspaces[0].skill_dirs == {"skill-creator": "/opt/skills/skill-creator"}
    assert (
        "Skill dir: /opt/skills/skill-creator (scripts/check.py; "
        "run scripts directly, do not dump source/refs unless stuck)\n"
    ) in captured_workspaces[0].active_skills

    # 2. skill_revision_eval.evaluate stages skills inside turn() and passes skill_dirs.
    captured_workspaces.clear()
    stage_mock.reset_mock()

    @asynccontextmanager
    async def fake_daytona(_settings):
        yield object()

    @asynccontextmanager
    async def fake_sandbox(_client, _settings):
        yield SimpleNamespace(id="sbx-rev")

    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", Mock())
    monkeypatch.setattr(skill_revision_eval.llm, "role_lm", lambda _: lm)
    monkeypatch.setattr(skill_revision_eval, "select_skills", Mock(return_value=selection))
    monkeypatch.setattr(skill_revision_eval.interpreter, "make_daytona_client", fake_daytona)
    monkeypatch.setattr(skill_revision_eval.interpreter, "ephemeral_sandbox", fake_sandbox)
    monkeypatch.setattr(
        skill_revision_eval.interpreter, "make_interpreter_factory", lambda *_a, **_kw: Mock()
    )
    monkeypatch.setattr(workspace_files, "stage_workspace_bytes", AsyncMock(return_value=[]))
    credentials = {role: SimpleNamespace(provider_name="Test") for role in ("root_lm", "sub_lm")}
    report = await skill_revision_eval.evaluate(settings, credentials, Mock())
    assert report["routing"]["passed"] is True
    assert stage_mock.await_count == 1
    assert captured_workspaces[0].skill_dirs == {"skill-creator": "/opt/skills/skill-creator"}
    assert (
        "Skill dir: /opt/skills/skill-creator (scripts/check.py; "
        "run scripts directly, do not dump source/refs unless stuck)\n"
    ) in captured_workspaces[0].active_skills
