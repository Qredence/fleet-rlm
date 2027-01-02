"""Print one small file as base64 JSON, or null when it can't be browsed.

Arguments: the workspace root and a relative path. Each folder is opened relative to the last, so
swapping one for a link can't redirect the read.
"""

import base64
import errno
import json
import os
import stat
import sys
from contextlib import ExitStack

root = sys.argv[1]
parts = sys.argv[2].split("/")
limit = 1024 * 1024
result = None
try:
    with ExitStack() as stack:
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(root, directory_flags)
        stack.callback(os.close, fd)
        for part in parts[:-1]:
            fd = os.open(part, directory_flags, dir_fd=fd)
            stack.callback(os.close, fd)
        file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(file_fd, "rb") as file:
            info = os.fstat(file.fileno())
            if stat.S_ISREG(info.st_mode):
                data = file.read(limit + 1) if info.st_size <= limit else None
                result = (
                    {"data": base64.b64encode(data).decode()}
                    if (data is not None and len(data) <= limit)
                    else {"too_large": True}
                )
except OSError as error:
    if error.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EACCES):
        raise
print(json.dumps(result))
