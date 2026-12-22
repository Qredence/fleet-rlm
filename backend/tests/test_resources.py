"""Source fingerprints must cover a module's code before and after it becomes a package."""

import pytest

from fleet_rlm import resources


def test_source_files_follow_a_module_split(tmp_path, monkeypatch):
    monkeypatch.setattr(resources, "PACKAGE_ROOT", tmp_path)
    (tmp_path / "agent.py").write_text("AGENT = 1\n")
    # Switching branches can leave an empty package directory beside the module.
    (tmp_path / "agent" / "__pycache__").mkdir(parents=True)
    (tmp_path / "skills" / "routing").mkdir(parents=True)
    (tmp_path / "skills" / "__init__.py").write_text("")
    (tmp_path / "skills" / "routing" / "gate.py").write_text("GATE = 1\n")

    assert resources.source_files("agent", "skills") == {
        "agent.py": b"AGENT = 1\n",
        "skills/__init__.py": b"",
        "skills/routing/gate.py": b"GATE = 1\n",
    }
    with pytest.raises(FileNotFoundError, match=r"fleet_rlm\.gone"):
        resources.source_files("agent", "gone")
