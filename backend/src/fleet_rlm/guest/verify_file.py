"""Exit with 1 unless a regular file has the expected bytes. Arguments: path, SHA-256, size."""

import hashlib
import os
import stat
import sys

with open(
    sys.argv[1],
    "rb",
    opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK),
) as file:
    info = os.fstat(file.fileno())
    expected_size = int(sys.argv[3])
    if not stat.S_ISREG(info.st_mode) or info.st_size != expected_size:
        raise SystemExit(1)
    digest = hashlib.file_digest(file, "sha256").hexdigest()
    if (digest, file.tell()) != (sys.argv[2], expected_size):
        raise SystemExit(1)
