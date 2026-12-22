"""Print the regular files a person can browse, or null when there are too many.

Argument: the workspace root.
"""

import json
import os
import stat
import sys

root = sys.argv[1]
entries = []
for directory, folders, names, fd in os.fwalk(root, follow_symlinks=False):
    folders[:] = sorted(
        name
        for name in folders
        if name != ".git" and not (directory == root and name == "artifacts")
    )
    for name in sorted(names):
        if name == ".git":
            continue
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            entries.append(
                {
                    "path": os.path.relpath(os.path.join(directory, name), root),
                    "size_bytes": info.st_size,
                    "revision": str(info.st_mtime_ns),
                }
            )
        if len(entries) > 5000:
            break
    if len(entries) > 5000:
        entries = None
        break
print(json.dumps(entries, separators=(",", ":")))
