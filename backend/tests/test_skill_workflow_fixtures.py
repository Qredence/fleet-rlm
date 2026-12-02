from pathlib import Path
from runpy import run_path

import pytest

_verify_chart = run_path(
    str(Path(__file__).resolve().parents[2] / "scripts" / "bundled_skill_cases.py")
)["verify_chart"]


@pytest.mark.parametrize(("eu", "us", "valid"), [(120, 80, True), (80, 120, False)])
def test_svg_verifier_checks_bar_geometry_not_only_labels(eu: int, us: int, valid: bool) -> None:
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg">
      <g id="patch_1">
        <path clip-path="url(#plot)" d="M 0 120 L 10 120 L 10 {120 - eu} L 0 {120 - eu} z"/>
      </g>
      <g id="patch_2">
        <path clip-path="url(#plot)" d="M 20 120 L 30 120 L 30 {120 - us} L 20 {120 - us} z"/>
      </g>
      <text x="5">EU 120</text><text x="25">US 80</text>
      <text>Region</text><text>Revenue EUR</text>
    </svg>""".encode()
    assert _verify_chart("artifacts/revenue.svg", svg) is valid
