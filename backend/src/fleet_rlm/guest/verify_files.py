"""Exit with 1 unless every path is a regular file with the expected bytes.

Arguments, repeated for each file: path, SHA-256, size.
"""

import hashlib
import os
import stat
import sys
from itertools import batched


def open_without_following(path, flags):
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


for path, sha256, size in batched(sys.argv[1:], 3, strict=True):
    with open(path, "rb", opener=open_without_following) as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != int(size):
            raise SystemExit(1)
        digest = hashlib.file_digest(file, "sha256").hexdigest()
        if (digest, file.tell()) != (sha256, int(size)):
            raise SystemExit(1)
