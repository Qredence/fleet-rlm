"""Empty the folders Fleet manages. Argument: the workspace root."""

import shutil
import sys
from pathlib import Path

for name in ("files", "artifacts"):
    path = Path(sys.argv[1]) / name
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)
