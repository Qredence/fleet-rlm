"""Files shipped with Fleet."""

import ast
import sys

from fleet_rlm import resources


def test_sandbox_scripts_need_only_the_standard_library():
    """They run on the image's Python, where Fleet and most of its dependencies are missing."""
    scripts = sorted((resources.PACKAGE_ROOT / "guest").glob("*.py"))
    assert scripts
    for script in scripts:
        code = resources.guest_script(script.stem)
        for node in ast.walk(ast.parse(code)):
            names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else []
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                assert name.partition(".")[0] in sys.stdlib_module_names, script.name
