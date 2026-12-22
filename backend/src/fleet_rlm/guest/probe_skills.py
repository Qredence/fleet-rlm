"""Print the folder of each Skill whose support files are already in the sandbox.

Arguments: the image's Skill folder, the staging folder, and JSON that maps each Skill name to its
digest and the SHA-256 of every support file.
"""

import hashlib
import json
import os
import stat
import sys
from contextlib import contextmanager
from pathlib import Path

WRITABLE = 0o222


def check(info, is_type, locked):
    """Refuse links, special files and, in a locked tree, anything writable."""
    if not is_type(info.st_mode) or (locked and info.st_mode & WRITABLE):
        raise PermissionError("Untrusted Skill entry")


@contextmanager
def open_regular(path, locked):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        check(os.fstat(fd), stat.S_ISREG, locked)
        yield handle


def support_files(folder, locked):
    check(folder.lstat(), stat.S_ISDIR, locked)
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        dirnames[:] = sorted(set(dirnames) - {"__pycache__"})
        for name in dirnames:
            check(Path(dirpath, name).lstat(), stat.S_ISDIR, locked)
        for name in sorted(filenames):
            if not name.endswith((".pyc", ".pyo")):
                yield Path(dirpath, name)


def matches(skill_dir, files, locked=False):
    """Whether a Skill folder holds exactly these support files."""
    found = {}
    try:
        check(skill_dir.lstat(), stat.S_ISDIR, locked)
        for folder in ("references", "scripts"):
            if not os.path.lexists(skill_dir / folder):
                continue
            for path in support_files(skill_dir / folder, locked):
                with open_regular(path, locked) as handle:
                    digest = hashlib.file_digest(handle, "sha256").hexdigest()
                found[path.relative_to(skill_dir).as_posix()] = digest
    except OSError:
        return False
    return found == files


def staged_digest(skill_dir):
    try:
        with open_regular(skill_dir / ".fleet_digest", locked=True) as handle:
            data = handle.read(257)
        return data.decode().strip() if len(data) <= 256 else None
    except (OSError, UnicodeDecodeError):
        return None


image_root, staged_root = (root.rstrip("/") for root in sys.argv[1:3])
try:
    staged_root_ok = stat.S_ISDIR(os.lstat(staged_root).st_mode)
except OSError:
    staged_root_ok = False

resolved = {}
for name, skill in json.loads(sys.argv[3]).items():
    staged = Path(staged_root, name)
    if matches(Path(image_root, name), skill["files"]):
        resolved[name] = f"{image_root}/{name}"
    elif (
        staged_root_ok
        and staged_digest(staged) == skill["digest"]
        and matches(staged, skill["files"], locked=True)
    ):
        resolved[name] = f"{staged_root}/{name}"

print(json.dumps(resolved, separators=(",", ":")))
