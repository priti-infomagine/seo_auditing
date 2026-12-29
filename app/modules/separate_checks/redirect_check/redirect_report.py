"""Standalone redirect-chain analysis module (single source of truth).

  - fetch_chain():            HTTP fetching that never auto-follows redirects, records every
                              hop, validates every hop target (SSRF hook) and flags
                              client-side (meta refresh / JS) redirect signals.
  - detect_client_redirect(): precise meta-refresh / tiny-JS-stub detector (decides when the
                              Chromium fallback is worth launching).
  - analyze_result():         puts each URL into exactly ONE state
                              (ok | redirected | broken | unreachable | loop | too_many_redirects)
                              and counts redirects = 3xx hops with Location + confirmed
                              client-side navigations. The final 200 is never a redirect.
  - build_findings():         findings with real fix text and a correct where_to_fix.
  - public_result():          the slim per-URL payload returned by the API.
  - probe_soft_404():         optional catch-all / SPA probe.
  - build_report():           full report; summary is derived from the same states.

Wired into: celery task -> service._execute -> SSE -> DB persistence -> router.
"""
from __future__ import annotations

import asyncio
import hashlib
import re
import socket
import ssl
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

import httpx

from app.modules.separate_checks.redirect_check.playwright_audit import (
    RedirectAuditResult,
)

REDIRECT_CODES = {301, 302, 303, 307, 308}
TEMPORARY_CODES = {302, 303, 307}
SEV_RANK = {"low": 1, "medium": 2, "high": 3}
BROKEN_STATES = {"broken", "unreachable", "loop", "too_many_redirects"}


class BlockedURL(Exception):
    """Raised by a validator when a hop target must not be requested (SSRF)."""


# --------------------------------------------------------------------------
# client-side redirect detection (meta refresh / JS location stub)
# --------------------------------------------------------------------------
_MAX_HTML_SNIFF_BYTES = 200_000
_MAX_STUB_TEXT_CHARS = 300     # a JS redirect stub has (almost) no visible text

_META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.I)
_META_REFRESH_RE = re.compile(r"http-equiv\s*=\s*['\"]?\s*refresh\b", re.I)
_META_CONTENT_RE = re.compile(r"content\s*=\s*(['\"])(.*?)\1", re.I | re.S)
_META_URL_RE = re.compile(r"url\s*=\s*['\"]?\s*([^'\";\s]+)", re.I)

# `location = "x"`, `window.location.href = 'x'` ...   (not `a.location`, `relocation`, `==`)
_JS_ASSIGN_RE = re.compile(
    r"(?<![\w$.])(?:(?:window|self|top|document)\s*\.\s*)?location"
    r"(?:\s*\.\s*href)?\s*=(?!=)\s*(['\"])([^'\"]+)\1", re.I)
# `location.replace("x")`, `window.location.assign('x')`
_JS_CALL_RE = re.compile(
    r"(?<![\w$.])(?:(?:window|self|top|document)\s*\.\s*)?location"
    r"\s*\.\s*(?:replace|assign)\s*\(\s*(['\"])([^'\"]+)\1", re.I)
_SCRIPT_STYLE_RE = re.compile(r"<(script|style|noscript)\b.*?</\1\s*>", re.I | re.S)
_TAG_RE = re.compile(r"<[^>]+>")


def detect_client_redirect(html: str) -> tuple[str | None, str | None]:
    """Return (signal, target) where signal is "meta_refresh" | "js" | None.

    * meta refresh needs a ``url=`` target (a plain reload is not a redirect).
    * a JS redirect only counts when the page is a stub (almost no visible text) and
      the target is a string literal - a full page with a click handler that sets
      ``location.href`` is NOT a redirect.
    """
    for tag in _META_TAG_RE.findall(html):
        if _META_REFRESH_RE.search(tag):
            content = _META_CONTENT_RE.search(tag)
            target = _META_URL_RE.search(content.group(2)) if content else None
            if target:
                return "meta_refresh", target.group(1)

    visible = _TAG_RE.sub(" ", _SCRIPT_STYLE_RE.sub(" ", html))
    if len(" ".join(visible.split())) <= _MAX_STUB_TEXT_CHARS:
        for rx in (_JS_ASSIGN_RE, _JS_CALL_RE):
            m = rx.search(html)
            if m:
                return "js", m.group(2)
    return None, None


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def host_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def _url_key(url: str | None) -> str:
    if not url:
        return ""
    p = urlsplit(url)
    host = (p.hostname or "").lower()
    try:
        port = p.port
    except ValueError:
        port = None
    if port is not None and not (
        (p.scheme == "http" and port == 80) or (p.scheme == "https" and port == 443)
    ):
        host = f"[{host}]" if ":" in host else host
        host = f"{host}:{port}"
    return f"{p.scheme}://{host}{p.path or '/'}?{p.query}"


def classify_error(exc: BaseException) -> str:
    """Walk the exception chain and return a specific error type."""
    chain, e = [], exc
    while e is not None and e not in chain:
        chain.append(e)
        e = e.__cause__ or e.__context__
    for e in chain:
        name = type(e).__name__
        if isinstance(e, BlockedURL):
            return "ssrf_blocked"
        if isinstance(e, socket.gaierror):
            return "dns_failure"
        if isinstance(e, ssl.SSLError):
            return "tls_error"
        if isinstance(e, ConnectionRefusedError):
            return "connection_refused"
        if isinstance(e, TimeoutError) or "Timeout" in name:
            return "timeout"
        if name == "TooManyRedirects":
            return "too_many_redirects"
    return "connection_failed"


# --------------------------------------------------------------------------
# fetching (httpx). Never auto-follow, record every hop.
# --------------------------------------------------------------------------
async def fetch_chain(
    client: httpx.AsyncClient,
    url: str,
    max_hops: int = 10,
    validator: Callable[[str], Awaitable[None]] | None = None,
) -> dict:
    """Follow redirects manually. ``max_hops`` = max number of REDIRECTS followed
    (so up to ``max_hops + 1`` requests). ``validator`` is awaited before EVERY
    request, including redirect targets, and must raise BlockedURL to refuse."""
    hops, seen, current = [], set(), url
    try:
        for _ in range(max_hops + 1):
            if current in seen:
                break
            seen.add(current)
            if validator is not None:
                await validator(current)
            t0 = time.perf_counter()
            r = await client.get(current, follow_redirects=False)
            ms = int((time.perf_counter() - t0) * 1000)
            loc = r.headers.get("location")
            hop = {
                "url": current,
                "status": r.status_code,
                "location": urljoin(current, loc) if loc else None,
                "latency_ms": ms,
            }
            ct = r.headers.get("content-type", "").lower()
            if r.status_code == 200 and ("text/html" in ct or "application/xhtml+xml" in ct):
                try:
                    html = r.content[:_MAX_HTML_SNIFF_BYTES].decode(r.encoding or "utf-8", "ignore")
                    signal, target = detect_client_redirect(html)
                    if signal:
                        hop["client_signal"] = signal
                        hop["client_target"] = urljoin(current, target) if target else None
                except Exception:  # noqa: BLE001 - sniffing must never break the check
                    pass
            hops.append(hop)
            if r.status_code in REDIRECT_CODES and hop["location"]:
                current = hop["location"]
                continue
            break
    except Exception as exc:  # noqa: BLE001
        return {"url": url, "hops": hops,
                "error": str(exc) or type(exc).__name__,
                "error_type": classify_error(exc)}
    return {"url": url, "hops": hops, "error": None, "error_type": None}


# --------------------------------------------------------------------------
# analysis of ONE url
# --------------------------------------------------------------------------
def _normalize_hops(raw_hops: list[dict]) -> list[dict]:
    """Copy hops into one shape and mark how each one leaves the page:
    kind="http"   -> 3xx with a Location header
    kind="client" -> a non-error hop followed by a hop on a different URL
                     (only a real browser navigation chain can produce this)."""
    hops = []
    for h in raw_hops:
        loc = h.get("location") or h.get("resolved")
        hops.append({
            "url": h["url"],
            "status": h.get("status"),
            "location": urljoin(h["url"], loc) if loc else None,
            "kind": None,
            "latency_ms": h.get("latency_ms", h.get("latencyMs")),
            "client_signal": h.get("client_signal"),
            "client_target": h.get("client_target"),
        })
    for i, h in enumerate(hops):
        status = h["status"]
        if status in REDIRECT_CODES and h["location"]:
            h["kind"] = "http"
        elif (i < len(hops) - 1 and (status is None or status < 400)
              and _url_key(hops[i + 1]["url"]) != _url_key(h["url"])):
            h["kind"] = "client"
            h["location"] = hops[i + 1]["url"]
    return hops


def analyze_result(raw: dict) -> dict:
    start = raw["url"]
    hops = _normalize_hops(raw.get("hops") or [])
    error, error_type = raw.get("error"), raw.get("error_type")

    redirect_hops = [h for h in hops if h["kind"]]
    last = hops[-1] if hops else None
    ends_in_redirect = bool(last and last["kind"] == "http")
    loop = bool(ends_in_redirect
                and _url_key(last["location"]) in {_url_key(h["url"]) for h in hops})

    # final status/url only exist if the chain ended in a real response
    if error or ends_in_redirect or not last:
        final_status, final_url = None, None
    else:
        final_status, final_url = last["status"], last["url"]

    if error or not hops:
        state = "unreachable"
    elif loop:
        state = "loop"
    elif ends_in_redirect:
        state = "too_many_redirects"
    elif final_status is not None and final_status >= 300:
        state = "broken"          # 4xx/5xx, or a 3xx without a Location header
    elif redirect_hops:
        state = "redirected"
    else:
        state = "ok"

    redirect_count = len(redirect_hops)
    target = final_url or (redirect_hops[-1]["location"] if redirect_hops else None)
    if redirect_count == 0 or not target:
        redirect_type = "none"
    else:
        redirect_type = "external" if host_of(target) != host_of(start) else "internal"

    # client-side redirect: confirmed by a browser navigation, or only suspected
    signal_hop = next((h for h in hops if h.get("client_signal")), None)
    client_signal = (signal_hop or {}).get("client_signal") or raw.get("client_signal")
    client_target = (signal_hop or {}).get("client_target") or raw.get("client_target")
    if any(h["kind"] == "client" for h in redirect_hops):
        client_redirect = "confirmed"
    elif client_signal and not raw.get("browser_checked"):
        client_redirect = "suspected"
    else:
        client_redirect = None     # signal seen, but a real browser did not navigate

    last_hop_status = last["status"] if last else None
    pending_target = last["location"] if last else None
    loop_target = last["location"] if loop else None
    cycle = None
    if loop:
        start_idx = next(
            (i for i, h in enumerate(hops)
             if _url_key(h["url"]) == _url_key(loop_target)),
            None,
        )
        if start_idx is not None:
            cycle = [h["url"] for h in hops[start_idx:]] + [loop_target]

    too_many = state == "too_many_redirects"
    stop_reason = ("loop" if loop else
                   "max_hops" if too_many else
                   "error" if error else
                   "final_response")

    return {
        "url": start,
        "state": state,
        "error": error,
        "error_type": error_type or ("no_response" if state == "unreachable" else None),
        "redirect_count": redirect_count,
        "redirect_type": redirect_type,
        "final_url": final_url,
        "final_status": final_status,
        "last_hop_status": last_hop_status,
        "pending_target": pending_target,
        "loop_target": loop_target,
        "cycle": cycle,
        "too_many_redirects": too_many,
        "stop_reason": stop_reason,
        "status_sequence": [h["status"] for h in hops],
        "client_redirect": client_redirect,
        "client_signal": client_signal,
        "client_target": client_target,
        "first_redirect_status": (redirect_hops[0]["status"]
                                  if redirect_hops and redirect_hops[0]["kind"] == "http" else None),
        "insecure": (urlsplit(start).scheme == "https" and bool(final_url)
                     and urlsplit(final_url).scheme == "http"),
        "is_loop": loop,
        "hops": hops,
        "source_pages": raw.get("source_pages") or [],
    }


def playwright_audit_to_analyzed(audit: RedirectAuditResult) -> dict:
    """Convert a Playwright RedirectAuditResult into the analyzed-dict shape
    consumed by build_findings / public_result.

    Fields mirror analyze_result()'s output so the rest of the pipeline works
    unchanged, plus the live-DOM signals (canonical, robots, noindex) captured
    by the browser.
    """
    hops = []
    for h in audit.hops:
        loc = h.location_header
        if h.redirect_type in ("http_3xx", "http_refresh"):
            kind = "http"
        elif h.redirect_type in ("meta_refresh", "javascript"):
            kind = "client"
        else:
            kind = None
        hops.append({
            "url": h.url,
            "status": h.status_code,
            "location": loc,
            "kind": kind,
            "latency_ms": None,
            "client_signal": h.redirect_type
            if h.redirect_type in ("meta_refresh", "javascript")
            else None,
            "client_target": loc if kind == "client" else None,
        })

    redirect_hops = [h for h in hops if h["kind"]]
    last = hops[-1] if hops else None
    ends_in_redirect = bool(last and last["kind"] == "http")

    if audit.issues and any(i.get("code") in ("REDIRECT_LOOP_OR_MAX_HOPS",) for i in audit.issues):
        state = "loop" if audit.has_loop else "too_many_redirects"
    elif ends_in_redirect:
        state = "too_many_redirects"
    elif last is not None and last["status"] is not None and last["status"] >= 300:
        state = "broken"
    elif redirect_hops:
        state = "redirected"
    else:
        state = "ok"

    client_redirect = (
        "confirmed" if audit.has_client_side_redirect else None
    )

    fatal_codes = {"BROWSER_UNAVAILABLE", "NAVIGATION_ERROR"}
    error = next((i.get("detail") for i in audit.issues if i.get("code") in fatal_codes), None)

    return {
        "url": audit.start_url,
        "state": state,
        "error": error,
        "error_type": None,
        "redirect_count": len(redirect_hops),
        "redirect_type": "none",
        "final_url": audit.final_url,
        "final_status": audit.final_status,
        "last_hop_status": last["status"] if last else None,
        "pending_target": last["location"] if last else None,
        "loop_target": None,
        "cycle": None,
        "too_many_redirects": state == "too_many_redirects",
        "stop_reason": "loop" if audit.has_loop else ("max_hops" if state == "too_many_redirects" else "final_response"),
        "status_sequence": [h["status"] for h in hops],
        "client_redirect": client_redirect,
        "client_signal": audit.hops[-1].redirect_type if audit.has_client_side_redirect else None,
        "client_target": audit.hops[-1].location_header if audit.has_client_side_redirect else None,
        "first_redirect_status": (
            redirect_hops[0]["status"] if redirect_hops and redirect_hops[0]["kind"] == "http" else None
        ),
        "insecure": False,
        "is_loop": audit.has_loop,
        "hops": hops,
        "source_pages": [],
        # --- live-DOM signals from Playwright ---
        "canonical": audit.canonical_url,
        "robots_content": audit.robots_content,
        "is_noindex": audit.is_noindex,
        "canonical_conflict": audit.canonical_conflict,
        "has_client_side_redirect": audit.has_client_side_redirect,
        "has_temporary_redirect": audit.has_temporary_redirect,
        "hop_count": audit.hop_count,
        "is_chain": audit.is_chain,
        "issues": audit.issues,
    }


def public_result(a: dict) -> dict:
    """The slim per-URL payload exposed by the API (no duplicate or internal fields)."""
    return {
        "url": a["url"],
        "state": a["state"],
        "redirect_count": a["redirect_count"],
        "redirect_type": a["redirect_type"],
        "final_url": a["final_url"],
        "final_status": a["final_status"],
        "error": a["error"],
        "error_type": a["error_type"],
        "client_redirect": a["client_redirect"],
        "hops": [{k: h[k] for k in ("url", "status", "location", "kind", "latency_ms")}
                 for h in a["hops"]],
    }


def _chain_record(a: dict, *, loop: bool) -> dict:
    """Build a structured chain/loop record with every observed hop status."""
    hops = a["hops"]
    return {
        "url": a["url"],
        "state": a["state"],
        "redirect_count": a["redirect_count"],
        "statuses": [h["status"] for h in hops],
        "status_path": " -> ".join(str(h["status"]) for h in hops),
        "hops": hops,
        "final_url": a["final_url"],
        "final_status": a["final_status"],
        "last_hop_status": a.get("last_hop_status"),
        "pending_target": a.get("pending_target"),
        "loop_target": a.get("loop_target"),
        "cycle": a.get("cycle"),
        "is_loop": a.get("is_loop", loop),
        "too_many_redirects": a.get("too_many_redirects", False),
        "stop_reason": a.get("stop_reason"),
        "redirect_type": a["redirect_type"],
        "client_redirect": a.get("client_redirect"),
        "source_pages": a.get("source_pages") or [],
    }


def _latency_metrics(analyzed: list[dict]) -> dict:
    samples: list[tuple[dict, int]] = []
    timeouts = 0
    for a in analyzed:
        if a.get("hops"):
            samples.append((a, sum(int(h.get("latency_ms") or 0) for h in a["hops"])))
        if a["state"] == "unreachable" and a.get("error_type") == "timeout":
            timeouts += 1

    threshold = 1000
    if not samples:
        return {
            "average_ms": 0,
            "max_ms": 0,
            "min_ms": 0,
            "total_ms": 0,
            "sample_count": 0,
            "timeout_count": timeouts,
            "slow_threshold_ms": threshold,
            "slow_urls": [],
        }

    totals = [total for _, total in samples]
    slow = sorted(samples, key=lambda item: (-item[1], item[0]["url"]))[:10]
    return {
        "average_ms": round(sum(totals) / len(totals), 2),
        "max_ms": max(totals),
        "min_ms": min(totals),
        "total_ms": sum(totals),
        "sample_count": len(samples),
        "timeout_count": timeouts,
        "slow_threshold_ms": threshold,
        "slow_urls": [
            {
                "url": a["url"],
                "total_latency_ms": total,
                "final_status": a.get("final_status"),
                "redirect_count": a["redirect_count"],
                "state": a["state"],
                "error_type": a.get("error_type"),
            }
            for a, total in slow
        ],
    }


def _status_distribution(analyzed: list[dict]) -> dict[str, int]:
    common = [200, 201, 204, 301, 302, 303, 304, 307, 308,
              400, 401, 403, 404, 405, 410, 500, 502, 503, 504]
    dist = {str(code): 0 for code in common}
    dist["none"] = 0
    for a in analyzed:
        status = a.get("last_hop_status")
        if status is None:
            dist["none"] += 1
        else:
            key = str(status)
            dist[key] = dist.get(key, 0) + 1
    return dist


# --------------------------------------------------------------------------
# findings for ONE analyzed url
# --------------------------------------------------------------------------
_ERROR_ADVICE = {
    "dns_failure": ("DNS lookup failed (domain does not resolve).",
                    "Check the domain is registered and has A/AAAA/CNAME records.",
                    "dns_or_domain_registration"),
    "connection_refused": ("Connection refused by the server.",
                           "Make sure the web server listens on 80/443 and the firewall allows it.",
                           "server_or_firewall"),
    "timeout": ("Request timed out.",
                "Check server load, firewall rules and network path to the host.",
                "server_or_network"),
    "tls_error": ("TLS/SSL handshake failed.",
                  "Install a valid certificate that covers this hostname and is not expired.",
                  "ssl_certificate"),
    "too_many_redirects": ("Redirect limit exceeded.",
                           "Flatten the chain so the URL reaches its target in one hop.",
                           "redirect_rules"),
    "ssrf_blocked": ("A URL in the chain points to a blocked/internal address.",
                     "Remove redirects to private, loopback or link-local hosts.",
                     "redirect_rules"),
    "browser_error": ("The browser check failed.",
                      "Retry; if it keeps failing, test the URL manually in a browser.",
                      "server_or_network"),
    "connection_failed": ("Could not connect for an unknown reason.",
                          "Retry and inspect the raw exception for the real cause.",
                          "server_or_network"),
    "no_response": ("No response was received.",
                    "Retry and inspect the raw exception for the real cause.",
                    "server_or_network"),
}


def build_findings(r: dict) -> list[dict]:
    url, out = r["url"], []

    def add(code, severity, message, evidence, fix, where):
        out.append({"code": code, "severity": severity,
                    "status": "fail" if severity == "high" else "warning",
                    "message": message, "evidence": evidence, "target_url": url,
                    "redirect_count": r["redirect_count"],
                    "final_status": r["final_status"],
                    "recommendation": {"fix": fix, "where_to_fix": where}})

    state, hops = r["state"], r["hops"]

    def _hop_text(h: dict) -> str:
        loc = f" -> {h['location']}" if h.get("location") else ""
        return f"{h.get('status')} {h['url']}{loc}"

    path = " -> ".join(_hop_text(h) for h in hops)

    if state == "unreachable":
        etype = r["error_type"]
        what, fix, where = _ERROR_ADVICE.get(etype, _ERROR_ADVICE["connection_failed"])
        add(etype if etype in _ERROR_ADVICE else "unreachable", "high",
            f"URL is unreachable: {url}", f"{what} ({r['error']})", fix, where)
    elif state == "loop":
        evidence = (f"{path} | last_hop_status={r.get('last_hop_status')} "
                    f"stop_reason={r.get('stop_reason')}")
        if r.get("cycle"):
            evidence += f" | cycle={' -> '.join(str(x) for x in r['cycle'])}"
        add("redirect_loop", "high", f"Redirect loop starting at {url}",
            evidence,
            "Remove or correct the rule that sends the URL back into the chain.",
            "redirect_rules")
    elif state == "too_many_redirects":
        evidence = (f"{path} | last_hop_status={r.get('last_hop_status')} "
                    f"pending_target={r.get('pending_target')} "
                    f"stop_reason={r.get('stop_reason')}")
        add("too_many_redirects", "high", f"Too many redirects from {url}",
            evidence,
            "Flatten the chain so the URL reaches its target in one hop.",
            "redirect_rules")
    elif state == "broken":
        fs = r["final_status"]
        add("broken_link", "high", f"URL ends in HTTP {fs}: {url}",
            f"final status {fs} at {hops[-1]['url']}",
            "Restore the page, or 301 it to the best replacement, and update links to it.",
            "source_pages" if r["source_pages"] else "server_config")

    if r["redirect_count"] > 1 and state in {"redirected", "broken"}:
        add("redirect_chain", "medium",
            f"Redirect chain ({r['redirect_count']} hops) for {url}", path,
            f"Redirect {url} straight to {r['final_url'] or hops[-1]['url']} in one hop.",
            "redirect_rules")

    if r["first_redirect_status"] in TEMPORARY_CODES:
        add("temporary_redirect", "low",
            f"Temporary redirect ({r['first_redirect_status']}) for {url}",
            f"first hop status {r['first_redirect_status']}",
            "If the move is permanent, use 301 (or 308 to keep the HTTP method).",
            "redirect_rules")

    if r["client_redirect"]:
        how = {"meta_refresh": "meta refresh tag", "js": "JavaScript redirect"}.get(
            r["client_signal"], "client-side redirect")
        confirmed = r["client_redirect"] == "confirmed"
        add("client_side_redirect", "medium" if confirmed else "low",
            f"{'Client-side redirect' if confirmed else 'Possible client-side redirect'} for {url}",
            f"{how}" + (f" -> {r['client_target']}" if r["client_target"] else "")
            + ("" if confirmed else " (not verified in a browser)"),
            "Replace it with a server-side 301 redirect so search engines pass link equity.",
            "server_config")

    if r["redirect_type"] == "internal" and r["redirect_count"] == 1 and r["source_pages"]:
        add("redirect_internal", "low", f"Internal links point to a redirecting URL: {url}",
            f"{url} -> {r['final_url']}",
            f"Update internal links to {r['final_url']} to save a hop.", "source_pages")

    if r["redirect_type"] == "external":
        target = r["final_url"] or hops[-1]["location"]
        add("redirect_external", "low", f"Redirect leaves the host for {url}",
            f"{host_of(url)} -> {host_of(target)}",
            "Confirm the host change is intended; update links to the final URL.",
            "source_pages" if r["source_pages"] else "redirect_rules")

    if r["insecure"]:
        add("https_downgrade", "medium", f"HTTPS downgraded to HTTP for {url}",
            f"{url} -> {r['final_url']}",
            "Redirect to the https:// version of the target.", "redirect_rules")

    if r.get("canonical_conflict"):
        add("canonical_redirect_conflict", "high",
            f"Canonical points back into redirect chain for {url}",
            f"canonical={r.get('canonical')} | chain={path}",
            "Remove the canonical or make it self-referencing to the final URL.",
            "server_config")

    if r.get("is_noindex") and r.get("redirect_count", 0) > 0:
        add("redirect_to_noindex", "medium",
            f"Redirect target is noindex for {url}",
            f"final_url={r.get('final_url')}",
            "Remove noindex from the final destination or change the redirect target.",
            "server_config")

    return out


# --------------------------------------------------------------------------
# optional: soft-404 probe (catch-all SPA / wrong server config)
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# optional: soft-404 probe (catch-all SPA / wrong server config)
# --------------------------------------------------------------------------
_DEFAULT_SOFT404_PROBES = 3


def _strip_dynamic(text: str) -> str:
    """Remove dynamic/volatile tokens so two page bodies can be compared structurally.

    Strips UUIDs, hex hashes, timestamps, numbers, URLs, paths and whitespace,
    leaving a stable signature that only changes when the actual page template
    or copy changes.
    """
    if not text:
        return ""
    sig = text
    sig = re.sub(r"[0-9a-fA-F]{8,}", "TOKEN", sig)        # uuids / hashes / nonces
    sig = re.sub(r"\d{4}[-/:]\d{2}[-/:]\d{2}", "DATE", sig)          # dates
    sig = re.sub(r"\d{2}:\d{2}:\d{2}", "TIME", sig)                  # times
    sig = re.sub(r"\b\d+\b", "NUM", sig)                             # bare numbers
    sig = re.sub(r"https?://[^\s'\"<>]+", "URL", sig)                # absolute URLs
    sig = re.sub(r"/[^\s'\"<>]+", "PATH", sig)                       # URL paths
    sig = re.sub(r"\s+", " ", sig)                                   # collapse whitespace
    return sig.strip().lower()


def _content_fingerprint(body: bytes | str | None) -> str:
    """Return a stable signature of a response body for soft-404 comparison."""
    if body is None:
        return ""
    if isinstance(body, bytes):
        try:
            body = body.decode("utf-8", "ignore")
        except Exception:
            return ""
    return hashlib.sha256(_strip_dynamic(body).encode("utf-8")).hexdigest()[:16]


def _is_trivial_body(body: bytes | str | None) -> bool:
    """True if the body is empty or essentially whitespace / a tiny stub."""
    if body is None:
        return True
    if isinstance(body, bytes):
        try:
            body = body.decode("utf-8", "ignore")
        except Exception:
            return True
    return len(body.strip()) < 8


async def probe_soft_404(client: httpx.AsyncClient, base_url: str,
                         num_probes: int = _DEFAULT_SOFT404_PROBES) -> list[dict]:
    """Probe several non-existent URLs and detect a soft-404 (catch-all) pattern.

    Strategy:
      1. Fetch a baseline "known missing" URL to capture the genuine 404 response
         (status + body fingerprint).
      2. Fetch ``num_probes`` additional random non-existent URLs.
      3. Flag a soft-404 when a probe returns HTTP 200 whose body fingerprint
         differs from the genuine 404 body AND matches a normal page's body —
         i.e. the server is rendering a soft page instead of 404.

    Returns a list of finding dicts (empty when no soft-404 is detected). Each
    finding carries ``probe_count`` and ``soft_404_count`` so the summary can
    expose coverage, not just a binary signal.
    """
    findings: list[dict] = []

    async def _fetch(path: str) -> dict:
        url = urljoin(base_url, path)
        try:
            r = await client.get(url, follow_redirects=False)
            return {
                "url": url,
                "status": r.status_code,
                "body": r.content,
                "fingerprint": _content_fingerprint(r.content),
                "headers": dict(r.headers),
            }
        except Exception as exc:  # network failure on a probe is not a soft-404
            return {"url": url, "status": None, "body": b"", "fingerprint": "",
                    "headers": {}, "error": str(exc)}

    # Baseline: a URL that genuinely should not exist.
    baseline = await _fetch(f"/{uuid.uuid4().hex}-not-found")
    baseline_fp = baseline["fingerprint"]
    baseline_trivial = _is_trivial_body(baseline["body"])
    baseline_soft404 = (baseline["status"] == 200
                        and not baseline_trivial
                        and baseline_fp)

    # Probes: several more random non-existent paths.
    probe_details: list[dict] = [
        await _fetch(f"/{uuid.uuid4().hex}-probe-{i}")
        for i in range(max(1, num_probes))
    ]

    # Determine a "normal page" fingerprint from any 200 response with a
    # non-trivial body (fall back to the baseline if it was a soft-404).
    normal_fp = ""
    for p in probe_details:
        if p["status"] == 200 and not _is_trivial_body(p["body"]) and p["fingerprint"]:
            normal_fp = p["fingerprint"]
            break
    if not normal_fp and baseline["status"] == 200 and not baseline_trivial:
        normal_fp = baseline_fp

    soft404_count = 0

    def _add_finding(p: dict, probe_type: str) -> None:
        nonlocal soft404_count
        soft404_count += 1
        findings.append({
            "code": "soft_404", "severity": "medium", "status": "warning",
            "message": "Server returns 200 for a URL that cannot exist",
            "evidence": f"{p['url']} -> {p['status']} (content-length "
                        f"{p['headers'].get('content-length')})",
            "target_url": p["url"], "redirect_count": 0, "final_status": p["status"],
            "recommendation": {"fix": "Return a real 404 for unknown routes (server rewrite rules "
                                      "or SPA server-side route validation).",
                               "where_to_fix": "server_config"},
            "probe_type": probe_type,
        })

    if baseline_soft404:
        _add_finding(baseline, "baseline")

    for p in probe_details:
        fp = p["fingerprint"]
        is_soft = (p["status"] == 200
                   and not _is_trivial_body(p["body"])
                   and fp
                   and fp != baseline_fp
                   and normal_fp
                   and fp == normal_fp)
        if is_soft:
            _add_finding(p, "probe")

    # Attach coverage metadata to every finding so the summary can report it.
    probe_count = 1 + len(probe_details)
    for f in findings:
        f["probe_count"] = probe_count
        f["soft_404_count"] = soft404_count
    return findings


# --------------------------------------------------------------------------
# full report
# --------------------------------------------------------------------------
def _ensure_analyzed(r: dict) -> dict:
    """Return r as an analyzed dict.

    The httpx path passes the raw fetch output; the Playwright path passes the
    already-analyzed dict (it carries ``hop_count``/``is_chain``). Detect the
    latter so build_report does not double-process it.
    """
    if "hop_count" in r and "is_chain" in r and "hops" in r:
        return r
    return analyze_result(r)


def build_report(domain: str, raw_results: list[dict],
                 extra_findings: list[dict] | None = None) -> dict:
    analyzed = [_ensure_analyzed(r) for r in raw_results]
    findings = [f for a in analyzed for f in build_findings(a)] + (extra_findings or [])

    states = [a["state"] for a in analyzed]
    chains = [_chain_record(a, loop=False) for a in analyzed
              if a["redirect_count"] > 1 and not a["is_loop"]]
    loops = [_chain_record(a, loop=True) for a in analyzed if a["is_loop"]]
    too_many_count = sum(a["state"] == "too_many_redirects" for a in analyzed)
    broken_destinations = sum(a["state"] == "broken" for a in analyzed)
    findings_by_severity = {
        "high": sum(f["severity"] == "high" for f in findings),
        "medium": sum(f["severity"] == "medium" for f in findings),
        "low": sum(f["severity"] == "low" for f in findings),
    }
    severity_rank = {"high": 3, "medium": 2, "low": 1}
    trigger_codes = sorted({f["code"] for f in findings},
                           key=lambda code: (-max((severity_rank.get(f["severity"], 0)
                                                  for f in findings if f["code"] == code),
                                                 default=0), code))
    summary = {
        "total_urls": len(analyzed),
        "redirects_found": sum(a["redirect_count"] > 0 for a in analyzed),
        "redirect_chains": len(chains),
        "broken": sum(s in BROKEN_STATES for s in states),
        "internal_redirects": sum(a["redirect_type"] == "internal" for a in analyzed),
        "external_redirects": sum(a["redirect_type"] == "external" for a in analyzed),
        "loops": len(loops),
        "too_many_redirects": too_many_count,
        "broken_destinations": broken_destinations,
        "client_redirects": sum(a["client_redirect"] is not None for a in analyzed),
        "insecure": sum(a["insecure"] for a in analyzed),
        "chains": chains,
        "loop_records": loops,
        "chain_length_distribution": {
            "2": sum(a["redirect_count"] == 2 for a in analyzed),
            "3": sum(a["redirect_count"] == 3 for a in analyzed),
            "4_plus": sum(a["redirect_count"] >= 4 for a in analyzed),
        },
        "status_distribution": _status_distribution(analyzed),
        "latency": _latency_metrics(analyzed),
        "soft_404": sum(f["code"] == "soft_404" for f in findings),
        "soft_404_probes": max((f.get("probe_count", 0) for f in findings
                                if f["code"] == "soft_404"), default=0),
        "other_findings": sum(f["code"] != "soft_404" for f in findings),
        "findings_count": len(findings),
        "findings_by_severity": findings_by_severity,
        "trigger_codes": trigger_codes,
        "by_status_class": {
            "ok": states.count("ok"),
            "redirect": states.count("redirected"),
            "broken": sum(s in {"broken", "loop", "too_many_redirects"} for s in states),
            "unreachable": states.count("unreachable"),
        },
    }

    # one recommendation per code, with how many URLs are affected
    recs: dict[str, dict] = {}
    for f in findings:
        rec_data = f.get("recommendation") or {}
        rec = recs.setdefault(f["code"], {
            "code": f["code"], "priority": f["severity"],
            "title": f["message"].split(":")[0],
            "fix": rec_data.get("fix", ""),
            "where_to_fix": rec_data.get("where_to_fix", "server_config"),
            "affected_count": 0, "examples": []})
        rec["affected_count"] += 1
        if len(rec["examples"]) < 3:
            rec["examples"].append(f["evidence"])

    top = max((SEV_RANK[f["severity"]] for f in findings), default=0)
    return {
        "check_id": str(uuid.uuid4()),
        "domain": domain,
        "status": "completed",
        "total_checked": len(analyzed),
        "results": [public_result(a) for a in analyzed],
        "findings": findings,
        "recommendations": sorted(recs.values(), key=lambda x: -SEV_RANK[x["priority"]]),
        "summary": summary,
        "overall_status": "ok" if top == 0 else ("warning" if top < 3 else "fail"),
        "severity": {0: "none", 1: "low", 2: "medium", 3: "high"}[top],
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


async def run_check(client: httpx.AsyncClient, domain: str, urls: list[str],
                    soft_404: bool = True, max_hops: int = 10,
                    validator: Callable[[str], Awaitable[None]] | None = None) -> dict:
    sem = asyncio.Semaphore(10)

    async def one(u):
        async with sem:
            return await fetch_chain(client, u, max_hops=max_hops, validator=validator)

    raw = await asyncio.gather(*(one(u) for u in urls))
    extra = await probe_soft_404(client, f"https://{domain}/") if soft_404 else []
    return build_report(domain, list(raw), extra)
