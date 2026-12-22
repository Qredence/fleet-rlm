"""Refuse provider and database addresses that reach private or metadata hosts."""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import SplitResult, urlsplit, urlunsplit

from ..config import psycopg_url

_METADATA_HOSTNAMES: frozenset[str] = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "instance-data",
        "instance-data.ec2.internal",
    }
)
_AWS_IPV6_METADATA = ipaddress.ip_address("fd00:ec2::254")

type _IP = ipaddress.IPv4Address | ipaddress.IPv6Address


class EndpointValidationError(ValueError):
    """Raised when a provider or database endpoint URL fails SSRF or syntax validation."""


def _check_ip_allowed(ip: _IP, *, allow_private: bool) -> None:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_link_local  # Includes the cloud metadata address, 169.254.169.254.
        or ip.is_multicast
        or ip.is_unspecified
        or ip == _AWS_IPV6_METADATA
        or (ip.version == 4 and (ip.is_reserved or ip.packed[0] == 0))
    ):
        raise EndpointValidationError(f"Endpoint IP address {ip} is blocked by SSRF policy")
    if not allow_private and (ip.is_reserved or not ip.is_global):
        raise EndpointValidationError(
            f"Private or loopback endpoint IP {ip} is blocked "
            "(enable FLEET_ALLOW_PRIVATE_LLM_ENDPOINTS=true to allow local endpoints)"
        )


def _resolve_and_check_host(hostname: str, port: int, *, allow_private: bool) -> None:
    normalized_host = hostname.strip().rstrip(".").lower()
    if not normalized_host:
        raise EndpointValidationError("Endpoint URL must include a valid hostname")
    if normalized_host in _METADATA_HOSTNAMES:
        raise EndpointValidationError(
            f"Endpoint host {normalized_host!r} is blocked by SSRF policy"
        )

    # Check direct IP literal before DNS lookup as well.
    try:
        literal_ip = ipaddress.ip_address(normalized_host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        _check_ip_allowed(literal_ip, allow_private=allow_private)

    try:
        infos = socket.getaddrinfo(normalized_host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, OSError) as error:
        raise EndpointValidationError(
            f"Could not resolve endpoint host {normalized_host!r}"
        ) from error

    resolved_ips: list[_IP] = []
    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        raw_ip = sockaddr[0]
        if not isinstance(raw_ip, str):
            continue
        # Strip IPv6 scope IDs like fe80::1%en0 if present.
        clean_ip = raw_ip.split("%", 1)[0]
        resolved_ips.append(ipaddress.ip_address(clean_ip))

    if not resolved_ips:
        raise EndpointValidationError(
            f"Endpoint host {normalized_host!r} resolved to no IP addresses"
        )
    for ip in resolved_ips:
        _check_ip_allowed(ip, allow_private=allow_private)


def _clean_url(url: str, kind: str) -> str:
    cleaned = url.strip()
    if not cleaned:
        raise EndpointValidationError(f"{kind} URL must not be empty")
    if any(ord(ch) < 32 or ch.isspace() for ch in cleaned):
        raise EndpointValidationError(f"{kind} URL contains whitespace or control characters")
    return cleaned


def _split_url(url: str, kind: str) -> tuple[SplitResult, str, int | None]:
    """Split a URL into its parts, host and port. The error can't quote it: it may hold a key."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as error:
        raise EndpointValidationError(f"{kind} URL is malformed") from error
    if not parts.hostname:
        raise EndpointValidationError(f"{kind} URL must include a hostname")
    if port == 0:
        raise EndpointValidationError(f"{kind} URL port is out of range")
    return parts, parts.hostname, port


def validate_endpoint_url(url: str, *, allow_private: bool = False) -> str:
    """Validate an HTTP(S) provider endpoint URL against DNS-resolved SSRF rules."""
    parts, host, port = _split_url(_clean_url(url, "Endpoint"), "Endpoint")
    if parts.scheme != "https" and not (
        parts.scheme == "http" and host in {"localhost", "127.0.0.1", "::1"}
    ):
        raise EndpointValidationError("Endpoint URL must use https, or http for a local host")
    if parts.username is not None or parts.password is not None:
        raise EndpointValidationError("Endpoint URL must not embed credentials")
    if parts.query or parts.fragment:
        raise EndpointValidationError(
            "Endpoint base URL must not contain query parameters or fragments"
        )
    default_port = 443 if parts.scheme == "https" else 80
    _resolve_and_check_host(host, port or default_port, allow_private=allow_private)
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


def validate_database_url(url: str, *, allow_private: bool = False) -> str:
    """Validate and normalize a PostgreSQL URL against DNS-resolved SSRF rules."""
    try:
        normalized = psycopg_url(_clean_url(url, "Database"))
    except ValueError as error:
        raise EndpointValidationError(str(error)) from error
    _, host, port = _split_url(normalized, "Database")
    _resolve_and_check_host(host, port or 5432, allow_private=allow_private)
    return normalized
