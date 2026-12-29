"""Playwright-based redirect audit with live DOM signal extraction.

Single URL audit that:
  * walks the Playwright request lineage (redirected_from) to rebuild the
    server-side 3xx chain,
  * waits js_wait_ms to capture client-side meta-refresh / JS navigations,
  * evaluates canonical + robots meta from the live DOM.

Uses the project's BrowserPool singleton so Chromium is shared across URLs
instead of being launched per request.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

from app.modules.crawler.rendering.browser_pool import BrowserPool, CrawlConfig


@dataclass
class RedirectHop:
    url: str
    status_code: int
    redirect_type: str  # "http_3xx" | "http_refresh" | "meta_refresh" | "javascript" | "final"
    location_header: str | None = None


@dataclass
class RedirectAuditResult:
    start_url: str
    final_url: str
    final_status: int
    hops: list[RedirectHop] = field(default_factory=list)
    hop_count: int = 0
    has_loop: bool = False
    is_chain: bool = False
    has_temporary_redirect: bool = False
    has_client_side_redirect: bool = False
    canonical_url: str | None = None
    canonical_conflict: bool = False
    is_noindex: bool = False
    issues: list[dict] = field(default_factory=list)
    robots_content: str = ""
    client_navigations: list[str] = field(default_factory=list)


def _normalize_url(url: str) -> str:
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    path = parsed.path or "/"
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{scheme}://{netloc}{path}{query}"


def _parse_refresh_header(header_val: str, base_url: str) -> str | None:
    # Matches patterns like: "0; url=https://example.com" or "5;URL=/new"
    match = re.search(r"url\s*=\s*['\"]?([^'\";\s]+)", header_val, re.IGNORECASE)
    if match:
        return urljoin(base_url, match.group(1))
    return None


async def audit_url_redirects_playwright(
    url: str,
    max_hops: int = 10,
    js_wait_ms: int = 2500,
    user_agent: str = "Mozilla/5.0 (compatible; SEOAuditBot/1.0)",
    browser_pool: BrowserPool | None = None,
) -> RedirectAuditResult:
    """Audit a single URL using Playwright navigation + live DOM evaluation."""
    hops: list[RedirectHop] = []
    visited: set[str] = set()
    client_navigations: list[str] = []
    has_loop = False
    pool = browser_pool or BrowserPool.get_instance()

    config = CrawlConfig(
        user_agent=user_agent,
        browser_timeout=20,
    )

    async with pool.get_page(config) as page:
        if page is None:
            return RedirectAuditResult(
                start_url=url,
                final_url=url,
                final_status=0,
                issues=[{
                    "severity": "CRITICAL",
                    "code": "BROWSER_UNAVAILABLE",
                    "detail": "Playwright browser pool could not provide a page.",
                }],
            )

        # Capture client-side (post-load) main-frame navigations
        def on_frame_navigated(frame):
            if frame == page.main_frame:
                client_navigations.append(frame.url)

        page.on("framenavigated", on_frame_navigated)

        try:
            response = await page.goto(
                url, wait_until="domcontentloaded", timeout=20000
            )
        except Exception as e:  # noqa: BLE001 - navigation failure must not crash the audit
            return RedirectAuditResult(
                start_url=url,
                final_url=url,
                final_status=0,
                issues=[{
                    "severity": "CRITICAL",
                    "code": "NAVIGATION_ERROR",
                    "detail": str(e),
                }],
            )

        # --- 1. Reconstruct server-side HTTP 3xx chain from Playwright lineage ---
        if response:
            chain_responses: list = []
            curr_req = response.request
            while curr_req is not None:
                resp = await curr_req.response()
                if resp:
                    chain_responses.append(resp)
                curr_req = curr_req.redirected_from
            chain_responses.reverse()

            for idx, resp in enumerate(chain_responses):
                norm = _normalize_url(resp.url)
                if norm in visited:
                    has_loop = True
                visited.add(norm)

                headers = await resp.all_headers()
                location = headers.get("location")
                refresh = headers.get("refresh")
                is_last_server_hop = idx == len(chain_responses) - 1

                if 300 <= resp.status < 400:
                    hops.append(
                        RedirectHop(
                            url=resp.url,
                            status_code=resp.status,
                            redirect_type="http_3xx",
                            location_header=urljoin(resp.url, location) if location else None,
                        )
                    )
                elif is_last_server_hop and refresh:
                    target = _parse_refresh_header(refresh, resp.url)
                    hops.append(
                        RedirectHop(
                            url=resp.url,
                            status_code=resp.status,
                            redirect_type="http_refresh",
                            location_header=target,
                        )
                    )
                else:
                    hops.append(
                        RedirectHop(
                            url=resp.url,
                            status_code=resp.status,
                            redirect_type="final",
                        )
                    )

        # --- 2. Wait briefly to capture client-side Meta Refresh or JS redirects ---
        initial_settled_url = page.url
        await page.wait_for_timeout(js_wait_ms)

        if page.url != initial_settled_url:
            meta_refresh_target = await page.evaluate(
                """() => {
                    const meta = document.querySelector('meta[http-equiv="refresh" i]');
                    return meta ? meta.getAttribute('content') : null;
                }"""
            )
            redirect_kind = "meta_refresh" if meta_refresh_target else "javascript"

            if hops and hops[-1].redirect_type == "final":
                hops[-1].redirect_type = redirect_kind
                hops[-1].location_header = page.url

            norm_new = _normalize_url(page.url)
            if norm_new in visited:
                has_loop = True
            visited.add(norm_new)

            hops.append(
                RedirectHop(
                    url=page.url,
                    status_code=200,
                    redirect_type="final",
                )
            )

        # --- 3. Inspect final settled destination for SEO alignment signals ---
        final_url = page.url
        final_status = hops[-1].status_code if hops else 0

        dom_signals = await page.evaluate(
            """() => {
                const canonicalEl = document.querySelector('link[rel="canonical" i]');
                const robotsEl = document.querySelector('meta[name="robots" i]');
                return {
                    canonical: canonicalEl ? canonicalEl.getAttribute('href') : null,
                    metaRobots: robotsEl ? robotsEl.getAttribute('content') : ''
                };
            }"""
        )

        x_robots = ""
        if response:
            final_headers = await response.all_headers()
            x_robots = final_headers.get("x-robots-tag", "")

    # --- 4. Evaluate SEO rules & build findings ---
    hop_count = max(0, len(hops) - 1)
    is_chain = hop_count >= 2
    has_temp = any(h.status_code in (302, 303, 307) for h in hops)
    has_client = any(h.redirect_type in ("http_refresh", "meta_refresh", "javascript") for h in hops)

    resolved_canonical = (
        urljoin(final_url, dom_signals["canonical"]) if dom_signals["canonical"] else None
    )
    earlier_urls = {_normalize_url(h.url) for h in hops[:-1]}
    canonical_conflict = bool(
        resolved_canonical and _normalize_url(resolved_canonical) in earlier_urls
    )

    combined_robots = f"{dom_signals['metaRobots']} {x_robots}".lower()
    is_noindex = "noindex" in combined_robots

    issues = []
    if has_loop or hop_count > max_hops:
        issues.append({
            "severity": "CRITICAL",
            "code": "REDIRECT_LOOP_OR_MAX_HOPS",
            "detail": f"Detected loop or exceeded {max_hops} hops (total hops: {hop_count})."
        })
    if final_status >= 400:
        issues.append({
            "severity": "CRITICAL",
            "code": "BROKEN_REDIRECT_TARGET",
            "detail": f"Redirect chain ended on HTTP {final_status} at {final_url}."
        })
    if canonical_conflict:
        issues.append({
            "severity": "CRITICAL",
            "code": "CANONICAL_REDIRECT_CONFLICT",
            "detail": f"Final page canonical ({resolved_canonical}) points back to a redirecting URL."
        })
    if is_chain:
        issues.append({
            "severity": "WARNING",
            "code": "REDIRECT_CHAIN",
            "detail": f"URL required {hop_count} hops to resolve; consolidate to a single 301."
        })
    if has_temp:
        issues.append({
            "severity": "WARNING",
            "code": "TEMPORARY_REDIRECT",
            "detail": "Chain contains 302/303/307 temporary redirect(s); use 301/308 for permanent moves."
        })
    if has_client:
        issues.append({
            "severity": "WARNING",
            "code": "CLIENT_SIDE_OR_REFRESH_REDIRECT",
            "detail": "Detected Refresh header, Meta Refresh, or JS redirect; replace with server-side 301."
        })
    if hop_count > 0 and is_noindex:
        issues.append({
            "severity": "WARNING",
            "code": "REDIRECT_TO_NOINDEX",
            "detail": f"Redirected URL lands on a noindex page ({final_url})."
        })

    return RedirectAuditResult(
        start_url=url,
        final_url=final_url,
        final_status=final_status,
        hops=hops,
        hop_count=hop_count,
        has_loop=has_loop,
        is_chain=is_chain,
        has_temporary_redirect=has_temp,
        has_client_side_redirect=has_client,
        canonical_url=resolved_canonical,
        canonical_conflict=canonical_conflict,
        is_noindex=is_noindex,
        issues=issues,
        robots_content=combined_robots,
        client_navigations=client_navigations,
    )
