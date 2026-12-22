"""Compare and label the database branch a dataset run uses."""

from __future__ import annotations

from urllib.parse import urlsplit

from ..config import Settings, psycopg_url


def db_endpoint_key(url: str) -> tuple[str | None, int, str]:
    """Return canonical (host, port, path) normalizing default port 5432 and trailing '.'."""
    parsed = urlsplit(psycopg_url(url))
    host = parsed.hostname.lower().rstrip(".") if parsed.hostname else None
    port = parsed.port if parsed.port is not None else 5432
    path = parsed.path.rstrip("/") or "/"
    return (host, port, path)


def same_db_endpoint(a: str, b: str | Settings) -> bool:
    """Compare two Postgres endpoints, normalizing default port 5432 and trailing DNS dots."""
    key_a = db_endpoint_key(a)
    if isinstance(b, Settings):
        return key_a in {db_endpoint_key(b.database_url), db_endpoint_key(b.database_direct_url)}
    return key_a == db_endpoint_key(b)


def redact_db_label(url: str) -> str:
    """Format a credential-free host/database label for UI display."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return "configured-branch"
    host = parsed.hostname or "branch"
    dbname = parsed.path.lstrip("/") or "neondb"
    return f"{host}/{dbname}"
