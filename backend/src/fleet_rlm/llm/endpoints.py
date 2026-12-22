"""Refuse provider and database addresses that reach private or metadata hosts."""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Sequence
from urllib.parse import urlsplit, urlunsplit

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
_ALWAYS_BLOCKED_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("169.254.0.0/16"),  # IPv4 link-local / cloud IMDS
    ipaddress.ip_network("0.0.0.0/8"),  # Unspecified / current network
    ipaddress.ip_network("224.0.0.0/4"),  # IPv4 multicast
    ipaddress.ip_network("240.0.0.0/4"),  # IPv4 reserved / broadcast
    ipaddress.ip_network("fe80::/10"),  # IPv6 link-local
    ipaddress.ip_network("fd00:ec2::254/128"),  # AWS IPv6 IMDS
    ipaddress.ip_network("ff00::/8"),  # IPv6 multicast
    ipaddress.ip_network("::/128"),  # IPv6 unspecified
)
_PRIVATE_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("127.0.0.0/8"),  # IPv4 loopback
    ipaddress.ip_network("10.0.0.0/8"),  # RFC1918
    ipaddress.ip_network("172.16.0.0/12"),  # RFC1918
    ipaddress.ip_network("192.168.0.0/16"),  # RFC1918
    ipaddress.ip_network("100.64.0.0/10"),  # CGNAT
    ipaddress.ip_network("::1/128"),  # IPv6 loopback
    ipaddress.ip_network("fc00::/7"),  # IPv6 unique local
)


class EndpointValidationError(ValueError):
    """Raised when a provider or database endpoint URL fails SSRF or syntax validation."""


def _unwrap_ip(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _check_ip_allowed(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_private: bool
) -> None:
    ip = _unwrap_ip(addr)
    if (
        ip.is_link_local
        or ip.is_unspecified
        or ip.is_multicast
        or any(ip in net for net in _ALWAYS_BLOCKED_NETWORKS)
    ):
        raise EndpointValidationError(f"Endpoint IP address {ip} is blocked by SSRF policy")
    if not allow_private and (
        ip.is_loopback
        or ip.is_private
        or ip.is_reserved
        or any(ip in net for net in _PRIVATE_NETWORKS)
    ):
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

    resolved_ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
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


def _endpoint_scheme(raw_scheme: str, hostname: str | None, schemes: Sequence[str]) -> str:
    allowed_schemes = {scheme.lower() for scheme in schemes}
    if hostname not in {"localhost", "127.0.0.1", "::1"}:
        allowed_schemes.discard("http")
    scheme = raw_scheme.lower()
    if scheme not in allowed_schemes:
        allowed_text = ", ".join(sorted(allowed_schemes))
        raise EndpointValidationError(
            f"Unsupported URL scheme {raw_scheme!r} (allowed: {allowed_text})"
        )
    return scheme


def validate_endpoint_url(
    url: str,
    *,
    allow_private: bool = False,
    schemes: Sequence[str] = ("https", "http"),
) -> str:
    """Validate an HTTP(S) provider endpoint URL against DNS-resolved SSRF rules."""
    cleaned = url.strip()
    if not cleaned:
        raise EndpointValidationError("Endpoint URL must not be empty")
    if any(ord(ch) < 32 or ch.isspace() for ch in cleaned):
        raise EndpointValidationError(
            "Endpoint URL contains invalid whitespace or control characters"
        )
    try:
        parsed = urlsplit(cleaned)
    except ValueError as error:
        raise EndpointValidationError(f"Malformed endpoint URL: {error}") from error

    scheme = _endpoint_scheme(parsed.scheme, parsed.hostname, schemes)
    if parsed.username is not None or parsed.password is not None:
        raise EndpointValidationError("Endpoint URL must not embed credentials")
    if parsed.query or parsed.fragment:
        raise EndpointValidationError(
            "Endpoint base URL must not contain query parameters or fragments"
        )
    if not parsed.hostname:
        raise EndpointValidationError("Endpoint URL must include a hostname")
    try:
        port = parsed.port
    except ValueError as error:
        raise EndpointValidationError("Endpoint URL contains an invalid port") from error
    if port == 0:
        raise EndpointValidationError("Endpoint URL port is out of range")

    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    _resolve_and_check_host(parsed.hostname, effective_port, allow_private=allow_private)
    path = parsed.path.rstrip("/")
    return urlunsplit((scheme, parsed.netloc, path, "", ""))


def validate_database_url(url: str, *, allow_private: bool = False) -> str:
    """Validate and normalize a PostgreSQL URL against DNS-resolved SSRF rules."""
    raw = url.strip()
    if not raw:
        raise EndpointValidationError("Database URL must not be empty")
    if any(ord(ch) < 32 or ch.isspace() for ch in raw):
        raise EndpointValidationError(
            "Database URL contains invalid whitespace or control characters"
        )
    try:
        normalized = psycopg_url(raw)
    except ValueError as error:
        raise EndpointValidationError(str(error)) from error
    try:
        parsed = urlsplit(normalized)
    except ValueError as error:
        raise EndpointValidationError(f"Malformed database URL: {error}") from error
    if not parsed.hostname:
        raise EndpointValidationError("Database URL must include a hostname")
    try:
        port = parsed.port
    except ValueError as error:
        raise EndpointValidationError("Database URL contains an invalid port") from error
    if port == 0:
        raise EndpointValidationError("Database URL port is out of range")

    effective_port = port if port is not None else 5432
    _resolve_and_check_host(parsed.hostname, effective_port, allow_private=allow_private)
    return normalized
