"""Shared public names for workspace files."""

import hashlib
import unicodedata
from pathlib import Path
from uuid import UUID

from fleet_rlm.interpreter import safe_workspace_component


def safe_component(name: str) -> bool:
    return safe_workspace_component(name) and ":" not in name and "%" not in name


def valid_file_path(path: str, *, roots: tuple[str, ...] = ("files", "artifacts")) -> bool:
    root, *parts = path.split("/")
    return root in roots and bool(parts) and all(map(safe_component, parts))


def result_path(session_id: UUID, path: str) -> str:
    """Where a turn's result goes in its project. Each thread path has its own project path."""
    name = Path(path)
    suffix = hashlib.sha256(f"{session_id}/{path}".encode()).hexdigest()[:20]
    stem = name.stem.encode()[:140].decode(errors="ignore")
    filename = unicodedata.normalize("NFC", f"{stem}-{suffix}{name.suffix[:16].rstrip()}")
    if filename.startswith("inline-message-"):
        filename = f"result-{filename}"
    return f"results/{filename if safe_component(filename) else f'result-{suffix}'}"
