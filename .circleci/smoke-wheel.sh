#!/usr/bin/env bash
set -euo pipefail

test "$#" -eq 1
smoke_dir=$(mktemp -d)
trap 'rm -rf "$smoke_dir"' EXIT
uv venv --python "${FLEET_SMOKE_PYTHON:-3.14}" "$smoke_dir"
smoke_python="$smoke_dir/bin/python"
uv pip install --python "$smoke_python" --index-url https://pypi.org/simple "$1"
uv pip check --python "$smoke_python"
cd "$smoke_dir"
FLEET_NO_UPDATE_CHECK=1 "$smoke_dir/bin/fleet-rlm" --version
"$smoke_python" -I - <<'PY'
import os
import re
from importlib.metadata import distributions, metadata, version
from io import BytesIO
from pathlib import Path

import dspy
from fastapi.testclient import TestClient
from PIL import Image

import fleet_rlm
from fleet_rlm import sandbox_image
from fleet_rlm.api import app
from fleet_rlm.config import Settings
from fleet_rlm.db import alembic_config_path
from fleet_rlm.evals import rlm_metric
from fleet_rlm.optimize import programs
from fleet_rlm.optimize_runs import builtin_rows
from fleet_rlm.resources import guest_script
from fleet_rlm.skills import SkillRegistry

if release_version := os.environ.get("FLEET_RELEASE_VERSION"):
    assert version("fleet-rlm") == release_version
about = metadata("fleet-rlm")
assert about.get_payload().startswith("# Fleet-RLM")
assert "LICENSE" in about.get_all("License-File")
# Fleet uses only the MLflow client. The full package more than doubles the install size.
installed = {package.name.lower() for package in distributions()}
assert not installed & {"mlflow", "pandas", "pyarrow", "scikit-learn", "scipy"}
settings = Settings.model_construct()
registry = SkillRegistry.load(settings.skills_dir, fallback_to_bundled=True)
expected_skills = {
    "chart-visualization", "data-analysis", "docx", "pdf", "pptx", "recursive-synthesis",
    "report-writing", "scientific-computing", "skill-creator", "web-research", "xlsx",
}
assert expected_skills <= {skill.name for skill in registry.skills}
pin_names = registry.pin_names()
assert "spreadsheet-audit" not in pin_names
keyed = Settings.model_construct(tavily_api_key="offline")
assert programs.skill_examples(builtin_rows("skills"), registry, keyed)
assert programs.memory_examples(builtin_rows("memory"))
_, cases = programs.agent_cases(builtin_rows("agent"), registry)
assert any(case.files for case in cases.values()) and any(case.web for case in cases.values())
with BytesIO() as buffer:
    image = Image.new("RGB", (100, 100))
    image.putpixel((0, 0), (255, 255, 255))
    image.save(buffer, format="PNG")
    example = dspy.Example(
        verifier={"type": "artifact", "artifacts": {"chart.png": {"png_nonblank": True}}},
    )
    prediction = dspy.Prediction(artifacts={"chart.png": buffer.getvalue()})
    assert rlm_metric(example, prediction).score == 1.0
assert "/healthz" in app.openapi()["paths"]
package = Path(fleet_rlm.__file__).parent
web = TestClient(app)  # Not entered, so no service starts.
page = web.get("/")
assert page.status_code == 200 and '<div id="root">' in page.text
scripts = re.findall(r'src="(/assets/[^"]+)"', page.text)
assert scripts and all(web.get(script).status_code == 200 for script in scripts)
assert web.get("/missing").status_code == 404
assert alembic_config_path() == package / "alembic.ini"
assert (package / "py.typed").is_file()
assert guest_script("worker")
assert (sandbox_image.image_context(Path("image-context")) / sandbox_image.IMAGE_DOCKERFILE).is_file()
assert (Path("image-context") / "backend/snapshot/requirements.lock").is_file()
assert (Path("image-context") / "backend/skills/xlsx/SKILL.md").is_file()
assert sandbox_image.user_image_name().startswith("fleet-rlm-")
PY
