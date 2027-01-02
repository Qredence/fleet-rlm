"""Print the regular files that differ from a manifest, or the name of the limit the scan hit.

Arguments: the artifact folder, the manifest file, and the entry and byte limits.
"""

import hashlib
import json
import os
import stat
import sys

root, manifest, entry_limit, byte_limit = sys.argv[1:]
with open(manifest, encoding="utf-8") as file:
    known = json.load(file)
os.unlink(manifest)
entries_left, bytes_left = int(entry_limit), int(byte_limit)
dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
files = []


class ScanLimit(Exception):
    pass


def hash_file(name, dir_fd):
    global bytes_left
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as data:
        info = os.fstat(data.fileno())
        if not stat.S_ISREG(info.st_mode):
            return None
        if info.st_size > bytes_left:
            raise ScanLimit("bytes")
        digest = hashlib.sha256()
        size = 0
        # Probe one byte past the remaining allowance to distinguish EOF from a growing file.
        while chunk := data.read(min(1024 * 1024, bytes_left + 1)):
            if len(chunk) > bytes_left:
                raise ScanLimit("bytes")
            bytes_left -= len(chunk)
            size += len(chunk)
            digest.update(chunk)
        return digest.hexdigest(), size


def walk(path, dir_fd, depth):
    global entries_left
    with os.scandir(dir_fd) as entries:
        for entry in entries:
            if entries_left == 0:
                raise ScanLimit("entries")
            entries_left -= 1
            mode = entry.stat(follow_symlinks=False).st_mode
            child = os.path.join(path, entry.name)
            if stat.S_ISDIR(mode):
                if depth == 64:
                    raise ScanLimit("depth")
                child_fd = os.open(entry.name, dir_flags, dir_fd=dir_fd)
                try:
                    walk(child, child_fd, depth + 1)
                finally:
                    os.close(child_fd)
            elif stat.S_ISREG(mode):
                info = hash_file(entry.name, dir_fd)
                if info is not None and known.get(child) != list(info):
                    digest, size = info
                    files.append({"path": child, "sha256": digest, "size_bytes": size})


try:
    if os.path.isdir(root) and not os.path.islink(root):
        root_fd = os.open(root, dir_flags)
        try:
            walk(root, root_fd, 0)
        finally:
            os.close(root_fd)
except ScanLimit as error:
    print(json.dumps(str(error)))
else:
    print(json.dumps(sorted(files, key=lambda item: item["path"])))
