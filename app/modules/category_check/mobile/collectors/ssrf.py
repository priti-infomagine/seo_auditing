"""
SSRF guard for the mobile-friendly audit module.

The audit API is public, so every URL fetched (pages, stylesheets,
@import hops, and every redirect hop) must be validated before the
browser or HTTP client touches it.

Rules:
* Only http and https schemes, ports 80 and 443.
* No credentials (user:pass) in URLs.
* DNS is resolved and ANY address that is private, loopback, link-local,
  reserved, multicast or metadata (IPv4, IPv6, IPv4-mapped) is rejected.
* Every redirect hop is validated, including stylesheet and @import hops.

The guard resolves DNS itself so callers can connect to a validated
address while keeping the correct Host header and TLS SNI (httpx
connects to the original host name; the guard ensures every address that
name resolves to is safe).
"""
from __future__ import annotations

import ipaddress
import re
import socket
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from ..constants import (
    ALLOWED_PORTS,
    ALLOWED_SCHEMES,
    BLOCKED_HOSTS,
    BLOCKED_HOST_SUFFIXES,
    BLOCKED_IP_NETWORKS,
)

_BLOCKED_NETWORKS = [ipaddress.ip_network(n, strict=False) for n in BLOCKED_IP_NETWORKS]


class SSRFError(ValueError):
    """Raised when a URL fails SSRF validation."""


def _is_blocked_ip(ip_str: str) -> bool:
    """True when an IP address is private/loopback/link-local/reserved/
    multicast/metadata or matches a blocked network."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True  # unparseable → treat as blocked
    # ipaddress built-in classifications.
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
    ):
        return True
    # IPv4-mapped IPv6 addresses (::ffff:a.b.c.d) → check the IPv4 part.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_blocked_ip(str(ip.ipv4_mapped))
    # Explicit blocked networks (covers documentation/example ranges etc.).
    for net in _BLOCKED_NETWORKS:
        try:
            if ip in net:
                return True
        except (TypeError, ValueError):
            continue
    return False


def validate_host(host: str) -> list[str]:
    """Resolve a host and return its public addresses, or raise SSRFError.

    Rejects if the host cannot be resolved or if ANY resolved address is
    blocked. This is the DNS-rebinding defence: every address the name
    resolves to must be safe.
    """
    if not host:
        raise SSRFError("URL has no host")
    host = host.rstrip(".").lower()
    try:
        addrinfo = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise SSRFError(f"Cannot resolve host: {host}") from exc

    public_addresses: list[str] = []
    for family, _socktype, _proto, _canonname, sockaddr in addrinfo:
        ip_str = sockaddr[0]
        if _is_blocked_ip(ip_str):
            raise SSRFError(
                f"SSRF protection: host '{host}' resolves to blocked address '{ip_str}'"
            )
        public_addresses.append(ip_str)

    if not public_addresses:
        raise SSRFError(f"Host '{host}' resolved to no usable addresses")
    return public_addresses


def validate_url(url: str) -> str:
    """Fully validate a URL for fetching.

    Returns the normalized URL. Raises SSRFError on any violation:
    bad scheme, disallowed port, credentials, blocked/private address,
    or unresolvable host.
    """
    if not isinstance(url, str) or not url:
        raise SSRFError("URL is required")

    try:
        parts = urlsplit(url.strip())
    except ValueError as exc:
        raise SSRFError("URL is not valid") from exc

    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise SSRFError(f"Only {', '.join(ALLOWED_SCHEMES)} URLs are allowed")

    if parts.username or parts.password:
        raise SSRFError("URLs with username or password are not allowed")

    host = parts.hostname
    if not host:
        raise SSRFError("URL has no host")

    # Reject literal IP hosts (use a domain name) to force DNS validation.
    try:
        ipaddress.ip_address(host)
        raise SSRFError("Use a domain name, not a literal IP address")
    except ValueError:
        pass

    if host in BLOCKED_HOSTS or host.endswith(BLOCKED_HOST_SUFFIXES):
        raise SSRFError("Internal hostnames are not allowed")

    port = parts.port
    if port is not None and port not in ALLOWED_PORTS:
        raise SSRFError(f"Only ports {', '.join(map(str, ALLOWED_PORTS))} are allowed")

    # DNS resolution + rebinding defence.
    validate_host(host)

    # Rebuild without default port, preserving scheme, host, path, query.
    netloc = host
    if port and port != {"http": 80, "https": 443}[scheme]:
        netloc = f"{host}:{port}"
    return urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))


def validate_redirect(location: str, base_url: str) -> str:
    """Validate a redirect ``Location`` value.

    Resolves relative locations against ``base_url`` then applies the same
    SSRF validation as ``validate_url``. Returns the validated absolute URL.
    """
    from urllib.parse import urljoin

    absolute = urljoin(base_url, location)
    return validate_url(absolute)


def validate_css_url(url: str, base_url: str) -> str:
    """Validate a stylesheet / @import URL (relative or absolute)."""
    return validate_redirect(url, base_url)


__all__ = [
    "SSRFError",
    "validate_css_url",
    "validate_host",
    "validate_redirect",
    "validate_url",
]
