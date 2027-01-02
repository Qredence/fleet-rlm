"""Deterministic validator mirroring Fleet's strict SKILL.md install schema."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml

MAX_SKILL_BYTES = 64 * 1024
MAX_DESCRIPTION_CHARS = 1024
RECOMMENDED_DESCRIPTION_CHARS = 300
PREVIEW_LIMIT_CHARS = 4000
PAIR_BODY_BUDGET_CHARS = 1950
_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def _parse_frontmatter(text: str) -> tuple[dict[str, Any] | None, str, list[str]]:
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return None, "", ["Expected YAML frontmatter starting with '---' on line 1"]
    end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), None)
    if end is None:
        return None, "", ["Missing closing '---' delimiter for YAML frontmatter"]
    try:
        metadata = yaml.safe_load("".join(lines[1:end]))
    except yaml.YAMLError as error:
        return None, "", [f"Invalid YAML frontmatter: {error}"]
    if not isinstance(metadata, dict):
        return None, "", ["YAML frontmatter must decode to a mapping"]
    body = "".join(lines[end + 1 :]).strip()
    return metadata, body, []


def _parse_tool_names(metadata: dict[str, Any], key: str, errors: list[str]) -> list[str]:
    value = metadata.get(key, [])
    if isinstance(value, str):
        value = value.split()
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        errors.append(f"{key} must contain nonempty names")
        return []
    return list(dict.fromkeys(item.strip() for item in value))


def _iter_strings(value: Any, seen: set[int] | None = None) -> list[str]:
    if isinstance(value, str):
        return [value]
    if seen is None:
        seen = set()
    obj_id = id(value)
    if isinstance(value, dict):
        if obj_id in seen:
            return []
        seen.add(obj_id)
        items: list[str] = []
        for k, v in value.items():
            items.extend(_iter_strings(k, seen))
            items.extend(_iter_strings(v, seen))
        return items
    if isinstance(value, list):
        if obj_id in seen:
            return []
        seen.add(obj_id)
        items = []
        for entry in value:
            items.extend(_iter_strings(entry, seen))
        return items
    return []


def _check_tokens(
    decoded: str,
    required_tokens: Sequence[str],
    forbidden_tokens: Sequence[str],
    metadata: dict[str, Any] | None = None,
) -> tuple[list[str], str | None]:
    errors: list[str] = []
    missing = [tok for tok in required_tokens if tok not in decoded]
    if missing:
        errors.append(f"Missing required tokens: {missing}")
    parsed_strings = _iter_strings(metadata) if forbidden_tokens and metadata is not None else []
    present_forbidden = [
        tok
        for tok in forbidden_tokens
        if tok in decoded or any(tok in value for value in parsed_strings)
    ]
    if present_forbidden:
        errors.append(f"Contains forbidden tokens: {present_forbidden}")
    scope_check = None
    if forbidden_tokens:
        scope_check = "scope check failed" if present_forbidden else "scope check passed"
    return errors, scope_check


def _validate_metadata(
    metadata: dict[str, Any],
    body: str,
    parent_dir: str | None,
    max_body_chars: int | None,
) -> tuple[dict[str, Any], list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    raw_name = metadata.get("name")
    name = raw_name.strip() if isinstance(raw_name, str) else ""
    if not name or not _NAME_RE.fullmatch(name) or len(name) > 64:
        errors.append("Skill name must be a lowercase kebab-case name of 1-64 characters")
    elif parent_dir is not None and name != parent_dir:
        errors.append(f"Skill name {name!r} must match parent directory {parent_dir!r}")

    raw_desc = metadata.get("description")
    description = raw_desc.strip() if isinstance(raw_desc, str) else ""
    if not description:
        errors.append("Skill description must be a nonempty string")
    elif len(description) > MAX_DESCRIPTION_CHARS:
        errors.append(
            f"Skill description exceeds {MAX_DESCRIPTION_CHARS} chars ({len(description)})"
        )
    elif len(description) > RECOMMENDED_DESCRIPTION_CHARS:
        warnings.append(
            f"Description is {len(description)} chars "
            f"(recommended <= {RECOMMENDED_DESCRIPTION_CHARS})"
        )

    if not body:
        errors.append("SKILL.md must include nonempty instructions after frontmatter")
    elif max_body_chars is not None and len(body) > max_body_chars:
        errors.append(f"Body length {len(body)} exceeds max_body_chars={max_body_chars}")

    tools_key = "allowed_tools" if "allowed_tools" in metadata else "allowed-tools"
    if "allowed_tools" in metadata:
        warnings.append("Use canonical 'allowed-tools' instead of 'allowed_tools'")
    allowed_tools = _parse_tool_names(metadata, tools_key, errors)
    mcp_servers = _parse_tool_names(metadata, "mcp_servers", errors)

    info = {
        "name": name or None,
        "description_chars": len(description),
        "body_chars": len(body),
        "allowed_tools": allowed_tools,
        "mcp_servers": mcp_servers,
        "fits_single_preview": bool(name and len(f"## {name}\n{body}") <= PREVIEW_LIMIT_CHARS),
        "fits_pair_budget": len(body) <= PAIR_BODY_BUDGET_CHARS,
    }
    return info, errors, warnings


def validate_skill_bytes(
    content: bytes,
    *,
    parent_dir: str | None = None,
    max_body_chars: int | None = None,
    required_tokens: Sequence[str] = (),
    forbidden_tokens: Sequence[str] = (),
) -> dict[str, Any]:
    """Validate raw SKILL.md bytes against Fleet's strict schema and token rules."""
    errors: list[str] = []
    if len(content) > MAX_SKILL_BYTES:
        errors.append(
            f"SKILL.md size {len(content)} bytes exceeds {MAX_SKILL_BYTES} bytes (64 KiB)"
        )
    if b"\x00" in content:
        errors.append("SKILL.md must not contain NUL bytes")
    try:
        decoded = content.decode("utf-8")
    except UnicodeDecodeError as error:
        return {
            "valid": False,
            "size_bytes": len(content),
            "errors": [*errors, f"Invalid UTF-8: {error}"],
        }

    metadata, body, fm_errors = _parse_frontmatter(decoded)
    errors.extend(fm_errors)
    info: dict[str, Any] = {"name": None, "description_chars": 0, "body_chars": len(body)}
    warnings: list[str] = []
    if metadata is not None:
        info, meta_errors, warnings = _validate_metadata(metadata, body, parent_dir, max_body_chars)
        errors.extend(meta_errors)

    token_errors, scope_check = _check_tokens(
        decoded, required_tokens, forbidden_tokens, metadata=metadata
    )
    errors.extend(token_errors)

    result: dict[str, Any] = {
        "valid": not errors,
        "size_bytes": len(content),
        **info,
        "warnings": warnings,
        "errors": errors,
    }
    if scope_check is not None:
        result["scope_check"] = scope_check
    return result


def validate_skill_file(
    path: str | Path,
    *,
    check_parent_dir: bool = True,
    max_body_chars: int | None = None,
    required_tokens: Sequence[str] = (),
    forbidden_tokens: Sequence[str] = (),
) -> dict[str, Any]:
    """Validate a SKILL.md file on disk."""
    target = Path(path)
    if not target.is_file():
        return {"valid": False, "path": str(target), "errors": ["File does not exist"]}
    parent_dir = target.parent.name if check_parent_dir else None
    result = validate_skill_bytes(
        target.read_bytes(),
        parent_dir=parent_dir,
        max_body_chars=max_body_chars,
        required_tokens=required_tokens,
        forbidden_tokens=forbidden_tokens,
    )
    if check_parent_dir and target.name != "SKILL.md":
        result["errors"].append(f"Filename must be 'SKILL.md', got {target.name!r}")
        result["valid"] = False
    result["path"] = str(target)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate a Fleet SKILL.md file.")
    parser.add_argument("path", type=Path, help="Path to SKILL.md")
    parser.add_argument("--no-parent-check", action="store_true")
    parser.add_argument("--max-body-chars", type=int, default=None)
    parser.add_argument("--required-tokens", nargs="*", default=())
    parser.add_argument("--forbidden-tokens", nargs="*", default=())
    args = parser.parse_args(argv)

    result = validate_skill_file(
        args.path,
        check_parent_dir=not args.no_parent_check,
        max_body_chars=args.max_body_chars,
        required_tokens=args.required_tokens,
        forbidden_tokens=args.forbidden_tokens,
    )
    print(json.dumps(result, indent=2))
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    sys.exit(main())
