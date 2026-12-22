#!/usr/bin/env bash
set -euo pipefail

test "$#" -eq 1
smoke_dir=$(mktemp -d)
trap 'rm -rf "$smoke_dir"' EXIT
uv venv --python "${FLEET_SMOKE_PYTHON:-3.13}" "$smoke_dir"
smoke_python="$smoke_dir/bin/python"
uv pip install --python "$smoke_python" --index-url https://pypi.org/simple "$1"
uv pip check --python "$smoke_python"
cd "$smoke_dir"
FLEET_NO_UPDATE_CHECK=1 "$smoke_dir/bin/fleet-rlm" --version
"$smoke_python" -I - <<'PY'
import os
from importlib.metadata import version
from io import BytesIO
from pathlib import Path

import dspy
from PIL import Image

import fleet_rlm
from fleet_rlm import cli
from fleet_rlm.api import app
from fleet_rlm.config import Settings
from fleet_rlm.db import alembic_config_path
from fleet_rlm.eval_metrics import rlm_metric
from fleet_rlm.opt_datasets import resolve_case_fixtures
from fleet_rlm.opt_runner import resolve_eval_datasets_dir
from fleet_rlm.optimize.datasets import load_memory_dataset, load_rlm_dataset, load_skills_dataset
from fleet_rlm.optimize.rlm_search import _build_case_specs
from fleet_rlm.resources import guest_script
from fleet_rlm.skills import SkillRegistry

if release_version := os.environ.get("FLEET_RELEASE_VERSION"):
    assert version("fleet-rlm") == release_version
settings = Settings.model_construct()
registry = SkillRegistry.load(settings.skills_dir, fallback_to_bundled=True)
expected_skills = {
    "chart-visualization", "data-analysis", "docx", "pdf", "pptx", "recursive-synthesis",
    "report-writing", "scientific-computing", "skill-creator", "web-research", "xlsx",
}
assert expected_skills <= {skill.name for skill in registry.skills}
pin_names = registry.pin_names()
assert "spreadsheet-audit" not in pin_names
datasets = resolve_eval_datasets_dir(settings)
assert load_skills_dataset(datasets / "skills.jsonl", registry)
assert load_memory_dataset(datasets / "memory.jsonl")
challenge = load_rlm_dataset(datasets / "challenge-v1" / "cases.jsonl", settings=settings)
assert {example.split for example in challenge} == {"train", "val", "holdout"}
challenge_specs, _ = _build_case_specs(challenge, freeze_fixtures=True)
assert len(challenge_specs) == 18 and all(spec.input_files for spec in challenge_specs.values())
examples = load_rlm_dataset(datasets / "rlm.jsonl", settings=settings, registry=registry)
specs, _ = _build_case_specs(examples)
fixture = next(spec for spec in specs.values() if spec.fixture_id)
files, web = resolve_case_fixtures(fixture)
assert files or web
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
assert alembic_config_path() == package / "alembic.ini"
assert (package / "py.typed").is_file()
assert guest_script("worker")
assert (cli.image_context(Path("image-context")) / cli.IMAGE_DOCKERFILE).is_file()
assert (Path("image-context") / "backend/snapshot/requirements.lock").is_file()
assert (Path("image-context") / "backend/skills/xlsx/SKILL.md").is_file()
PY
