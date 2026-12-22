"""Delete every managed entry whose bytes don't match, and print the names that do.

Arguments: the workspace root, and JSON that maps each path to its SHA-256 and size.
"""

import hashlib
import json
import shutil
import stat
import sys
from pathlib import Path

root = Path(sys.argv[1])
expected = json.loads(sys.argv[2])
directories = {Path("files"), Path("artifacts")}
for name in expected:
    directories.update(Path(name).parents)
matched = []


def reconcile(relative):
    path = root / relative
    info = path.lstat()
    if stat.S_ISDIR(info.st_mode):
        if relative not in directories:
            shutil.rmtree(path)
            return
        for child in path.iterdir():
            reconcile(relative / child.name)
        return
    name = str(relative)
    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and name in expected:
        digest, size = expected[name]
        if info.st_size == size:
            with path.open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() == digest:
                    matched.append(name)
                    return
    path.unlink()


for name in ("files", "artifacts"):
    path = root / name
    if path.exists() or path.is_symlink():
        reconcile(Path(name))
    path.mkdir(exist_ok=True)
print(json.dumps(matched))
