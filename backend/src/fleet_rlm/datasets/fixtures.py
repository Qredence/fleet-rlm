"""Find the files a dataset case needs."""

from __future__ import annotations

import importlib.util
import json
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field as data_field
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from ..config import Settings
from ..resources import BACKEND_ROOT, bundled
from .rows import InlineFiles, checked


@dataclass(frozen=True, slots=True)
class CaseSpec:
    case_id: str
    fixture_id: str | None = None
    fixtures_module_path: Path | None = None
    fixtures_fallback_dirs: tuple[Path, ...] = ()
    input_files: dict[str, bytes] = data_field(default_factory=dict)
    web_fixtures: dict[str, Any] | None = None
    enable_web_tools: bool = False
    enable_spawn_agent: bool = True
    skill_names: tuple[str, ...] = ()


_FIXTURE_MODULE_CACHE: dict[Path, Any] = {}
_FIXTURE_CACHE_LOCK = threading.Lock()


def _load_fixtures_module(module_path: Path) -> Any:
    resolved = module_path.resolve()
    with _FIXTURE_CACHE_LOCK:
        cached = _FIXTURE_MODULE_CACHE.get(resolved)
        if cached is not None:
            return cached
        if not resolved.is_file():
            raise FileNotFoundError(f"Fixtures module not found: {resolved}")
        spec = importlib.util.spec_from_file_location(
            f"fleet_eval_fixtures_{abs(hash(str(resolved)))}", resolved
        )
        if spec is None or spec.loader is None:
            raise ValueError(f"Cannot load fixtures module from {resolved}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        if not hasattr(module, "get_case_fixtures"):
            raise ValueError(
                f"Fixtures module {resolved} must define get_case_fixtures(fixture_id)"
            )
        _FIXTURE_MODULE_CACHE[resolved] = module
        return module


def fixture_search_paths(
    dataset_path: Path,
    settings: Settings | None = None,
) -> tuple[Path | None, tuple[Path, ...]]:
    """Resolve sibling fixtures.py (preferred) and fallback eval_datasets/fixtures search roots."""
    directories = [dataset_path.parent]
    if settings:
        configured = settings.eval_datasets_dir
        directories.append(configured)
        if not configured.is_absolute():
            directories.append(BACKEND_ROOT / configured)
    directories.append(bundled("eval_datasets"))
    roots = dict.fromkeys((directory / "fixtures").resolve() for directory in directories)
    modules = (
        directory / name
        for directory in directories
        for name in ("fixtures.py", "fixtures/__init__.py")
    )
    return next((path for path in modules if path.is_file()), None), tuple(
        root for root in roots if root.is_dir()
    )


def _load_fixture_from_dir(
    fixtures_dir: Path,
    fixture_id: str,
) -> tuple[dict[str, bytes], dict[str, Any] | None] | None:
    if not fixture_id or any(x in fixture_id for x in ("/", "\\", "..")):
        return None
    base = fixtures_dir.resolve()
    if not base.is_dir():
        return None

    # 1. Directory of static fixture files: eval_datasets/fixtures/<fixture_id>/...
    subdir = (base / fixture_id).resolve()
    if subdir.is_relative_to(base) and subdir.is_dir():
        return _directory_fixture(subdir)
    # 2. JSON bundle: eval_datasets/fixtures/<fixture_id>.json
    json_path = (base / f"{fixture_id}.json").resolve()
    if json_path.is_relative_to(base) and json_path.is_file():
        payload = json.loads(json_path.read_text(encoding="utf-8"))
        if not isinstance(payload, Mapping):
            raise ValueError(f"Fixture file {json_path} must contain a JSON object")
        read_files = TypeAdapter(InlineFiles).validate_python
        files = checked(read_files, payload.get("files"), location=str(json_path))
        raw_web = payload.get("web")
        web = dict(raw_web) if isinstance(raw_web, Mapping) else None
        return files, web

    # 3. Module per fixture: eval_datasets/fixtures/<fixture_id>.py
    py_path = (base / f"{fixture_id}.py").resolve()
    if py_path.is_relative_to(base) and py_path.is_file():
        return _module_fixture(py_path, fixture_id, strict=False)
    return None


def _module_fixture(path: Path, fixture_id: str, *, strict: bool = True):
    module = _load_fixtures_module(path)
    payload = module.get_case_fixtures(fixture_id)
    if not isinstance(payload, Mapping):
        raise ValueError(
            f"get_case_fixtures({fixture_id!r}) must return a mapping with 'files'/'web'"
        )
    raw_files = payload.get("files") or {}
    if not isinstance(raw_files, Mapping):
        raise ValueError(f"Fixture {fixture_id!r} 'files' must be a mapping")
    files = {
        str(rel_path): (content if isinstance(content, bytes) else str(content).encode("utf-8"))
        for rel_path, content in raw_files.items()
    }
    raw_web = payload.get("web")
    if strict and raw_web is not None and not isinstance(raw_web, Mapping):
        raise ValueError(f"Fixture {fixture_id!r} 'web' must be a mapping or None")
    web = dict(raw_web) if isinstance(raw_web, Mapping) else None
    return files, web


def resolve_case_fixtures(spec: CaseSpec) -> tuple[dict[str, bytes], dict[str, Any] | None]:
    files, web = _named_fixture(spec, spec.fixture_id) if spec.fixture_id else ({}, None)
    files.update(spec.input_files)
    return files, dict(spec.web_fixtures) if spec.web_fixtures is not None else web


def _named_fixture(spec: CaseSpec, fixture_id: str):
    missing = None
    if spec.fixtures_module_path:
        try:
            return _module_fixture(spec.fixtures_module_path, fixture_id)
        except KeyError as error:
            missing = error
    for folder in spec.fixtures_fallback_dirs:
        if loaded := _load_fixture_from_dir(folder, fixture_id):
            return loaded
    if missing is not None:
        raise missing
    raise FileNotFoundError(
        f"Case {spec.case_id!r} references fixture_id={fixture_id!r}, "
        "but no fixtures.py module or eval_datasets/fixtures/ entry was found"
    )


def _directory_fixture(subdir: Path):
    files: dict[str, bytes] = {}
    web: dict[str, Any] | None = None
    for file_path in sorted(subdir.rglob("*")):
        if not file_path.is_file():
            continue
        rel = file_path.relative_to(subdir).as_posix()
        if rel == "web.json":
            parsed_web = json.loads(file_path.read_text(encoding="utf-8"))
            if isinstance(parsed_web, Mapping):
                web = dict(parsed_web)
            continue
        files[rel] = file_path.read_bytes()
    return files, web
