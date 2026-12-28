"""
SSRF guard tests — no live network. socket.getaddrinfo is monkeypatched to
control resolved addresses.
"""
from __future__ import annotations

from app.modules.category_check.mobile.collectors.ssrf import SSRFError, validate_url


def _resolve_to(addresses):
    """Monkeypatch factory returning a getaddrinfo that yields addresses."""

    def fake(host, port, *args, **kwargs):
        import socket as _socket

        results = []
        for ip in addresses:
            family = (_socket.AF_INET6 if ":" in ip else _socket.AF_INET)
            results.append((family, _socket.SOCK_STREAM, 6, "", (ip, 0, 0, 0)))
        return results

    return fake


def test_public_domain_ok(monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", _resolve_to(["93.184.216.34"]))
    assert validate_url("https://example.com/page") == "https://example.com/page"


def test_private_ipv4_rejected(monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", _resolve_to(["10.0.0.5"]))
    try:
        validate_url("https://example.com/")
        assert False, "expected SSRFError"
    except SSRFError as exc:
        assert "blocked" in str(exc).lower() or "SSRF" in str(exc)


def test_loopback_rejected(monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", _resolve_to(["127.0.0.1"]))
    try:
        validate_url("http://localhost/")
        assert False, "expected SSRFError"
    except SSRFError:
        pass


def test_link_local_rejected(monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", _resolve_to(["169.254.169.254"]))
    try:
        validate_url("http://example.com/")
        assert False, "expected SSRFError"
    except SSRFError:
        pass


def test_private_ipv6_rejected(monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", _resolve_to(["fc00::1"]))
    try:
        validate_url("https://example.com/")
        assert False, "expected SSRFError"
    except SSRFError:
        pass


def test_multicast_rejected(monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", _resolve_to(["224.0.0.1"]))
    try:
        validate_url("https://example.com/")
        assert False, "expected SSRFError"
    except SSRFError:
        pass


def test_any_blocked_address_rejected_dns_rebinding(monkeypatch):
    """DNS rebinding: one public + one private -> reject (ANY address must be safe)."""
    monkeypatch.setattr("socket.getaddrinfo", _resolve_to(["93.184.216.34", "10.0.0.5"]))
    try:
        validate_url("https://example.com/")
        assert False, "expected SSRFError"
    except SSRFError:
        pass


def test_reserved_network_rejected(monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", _resolve_to(["240.0.0.1"]))
    try:
        validate_url("https://example.com/")
        assert False, "expected SSRFError"
    except SSRFError:
        pass


def test_bad_scheme_rejected():
    try:
        validate_url("ftp://example.com/")
        assert False, "expected SSRFError"
    except SSRFError:
        pass


def test_credentials_rejected():
    try:
        validate_url("https://user:pass@example.com/")
        assert False, "expected SSRFError"
    except SSRFError:
        pass


def test_disallowed_port_rejected():
    try:
        validate_url("https://example.com:8080/")
        assert False, "expected SSRFError"
    except SSRFError:
        pass


def test_literal_ip_rejected():
    try:
        validate_url("https://10.0.0.1/")
        assert False, "expected SSRFError"
    except SSRFError:
        pass


def test_internal_hostname_rejected():
    try:
        validate_url("http://localhost/")
        assert False, "expected SSRFError"
    except SSRFError:
        pass


def test_unresolvable_host_rejected(monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", lambda *a, **k: (_ for _ in ()).throw(__import__("socket").gaierror("fail")))
    try:
        validate_url("https://example.invalid/")
        assert False, "expected SSRFError"
    except SSRFError:
        pass
