"""Create the managed folders, or exit with 42 for an incompatible runtime.

Arguments: the expected DSPy and Pydantic versions and the two folders.
"""

import os
import sys
from importlib.metadata import PackageNotFoundError, version

try:
    ok = (
        sys.version_info[:2] == (3, 14)
        and version("dspy") == sys.argv[1]
        and version("pydantic") == sys.argv[2]
    )
except PackageNotFoundError:
    ok = False
if not ok:
    sys.exit(42)
os.makedirs(sys.argv[3], exist_ok=True)
os.makedirs(sys.argv[4], exist_ok=True)
