"""Replace one staged Skill with empty folders. Arguments: staging root, name, JSON folders."""

import json
import os
import shutil
import stat
import sys
from pathlib import Path

root = Path(sys.argv[1])
target = root / sys.argv[2]
subdirs = json.loads(sys.argv[3])

if root.is_symlink() or (root.exists() and not root.is_dir()):
    root.unlink()
root.mkdir(parents=True, exist_ok=True)

if target.is_symlink() or target.is_file():
    target.unlink()
elif target.exists():
    for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
        os.chmod(dirpath, stat.S_IRWXU)
        for entry in (*dirnames, *filenames):
            path = Path(dirpath) / entry
            if not path.is_symlink():
                os.chmod(path, stat.S_IRWXU)
    shutil.rmtree(target)

target.mkdir(parents=True, exist_ok=True)
for rel_dir in subdirs:
    (target / rel_dir).mkdir(parents=True, exist_ok=True)
