"""Create the managed folders, or exit with 42 when the image has another DSPy version.

Arguments: the expected DSPy version and the two folders.
"""

import os
import sys
from importlib.metadata import PackageNotFoundError, version

try:
    ok = version("dspy") == sys.argv[1]
except PackageNotFoundError:
    ok = False
if not ok:
    sys.exit(42)
os.makedirs(sys.argv[2], exist_ok=True)
os.makedirs(sys.argv[3], exist_ok=True)
