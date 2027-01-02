"""The one-shot jobs the host runs inside a sandbox. Arguments: a job's name, then its own.

This runs on the image's Python, or a stale one that must still parse it, with the standard library only.
"""

import base64
import errno
import hashlib
import json
import os
import shutil
import stat
import sys
from contextlib import ExitStack, contextmanager
from importlib.metadata import PackageNotFoundError, version
from itertools import batched
from pathlib import Path


def prepare_workspace(args):
    """Create the managed folders, or exit with 42 for an incompatible runtime.

    Arguments: the expected DSPy and Pydantic versions, then any folders to create.
    """
    try:
        ok = (
            sys.version_info[:2] == (3, 14)
            and version("dspy") == args[0]
            and version("pydantic") == args[1]
        )
    except PackageNotFoundError:
        ok = False
    if not ok:
        sys.exit(42)
    for folder in args[2:]:
        os.makedirs(folder, exist_ok=True)


def reset_workspace(args):
    """Empty the folders Fleet manages. Argument: the workspace root."""
    for name in ("files", "artifacts"):
        path = Path(args[0]) / name
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.exists():
            shutil.rmtree(path)
        path.mkdir(parents=True, exist_ok=True)


def reconcile_workspace(args):  # noqa: C901
    """Delete every managed entry whose bytes don't match, and print the names that do.

    Arguments: the workspace root, and JSON that maps each path to its SHA-256 and size.
    """
    root = Path(args[0])
    expected = json.loads(args[1])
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


def verify_files(args):
    """Exit with 1 unless every path is a regular file with the expected bytes.

    Arguments, repeated for each file: path, SHA-256, size.
    """

    def open_without_following(path, flags):
        return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    for path, sha256, size in batched(args, 3, strict=True):
        with open(path, "rb", opener=open_without_following) as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != int(size):
                raise SystemExit(1)
            digest = hashlib.file_digest(file, "sha256").hexdigest()
            if (digest, file.tell()) != (sha256, int(size)):
                raise SystemExit(1)


def prepare_skill(args):
    """Replace one staged Skill with an empty folder. Arguments: the staging root and its name."""
    root = Path(args[0])
    target = root / args[1]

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

    target.mkdir()


def probe_skills(args):  # noqa: C901
    """Print the folder of each Skill whose support files are already in the sandbox.

    Arguments: the image's Skill folder, the staging folder, and JSON that maps each Skill name to the
    SHA-256 of every support file.
    """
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

    image_root, staged_root = (root.rstrip("/") for root in args[:2])
    try:
        staged_root_ok = stat.S_ISDIR(os.lstat(staged_root).st_mode)
    except OSError:
        staged_root_ok = False

    resolved = {}
    for name, files in json.loads(args[2]).items():
        if matches(Path(image_root, name), files):
            resolved[name] = f"{image_root}/{name}"
        elif staged_root_ok and matches(Path(staged_root, name), files, locked=True):
            resolved[name] = f"{staged_root}/{name}"

    print(json.dumps(resolved, separators=(",", ":")))


def list_files(args):
    """Print the regular files a person can browse, or null when there are too many.

    Argument: the workspace root.
    """
    root = args[0]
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


def read_file(args):
    """Print one small file as base64 JSON, or null when it can't be browsed.

    Arguments: the workspace root and a relative path. Each folder is opened relative to the last, so
    swapping one for a link can't redirect the read.
    """
    root = args[0]
    parts = args[1].split("/")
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


def scan_artifacts(args):  # noqa: C901
    """Print the regular files that differ from a manifest, or the name of the limit the scan hit.

    Arguments: the artifact folder, the manifest file, and the entry and byte limits.
    """
    root, manifest, entry_limit, byte_limit = args
    with open(manifest, encoding="utf-8") as file:
        known = json.load(file)
    os.unlink(manifest)
    entries_left, bytes_left = int(entry_limit), int(byte_limit)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    files = []

    class ScanLimit(Exception):
        pass

    def hash_file(name, dir_fd):
        nonlocal bytes_left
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
        nonlocal entries_left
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


JOBS = {
    job.__name__: job
    for job in (
        prepare_workspace,
        reset_workspace,
        reconcile_workspace,
        verify_files,
        prepare_skill,
        probe_skills,
        list_files,
        read_file,
        scan_artifacts,
    )
}
JOBS[sys.argv[1]](sys.argv[2:])
