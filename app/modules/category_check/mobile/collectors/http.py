"""
HTTP collector for the mobile-friendly check module.

Fetches HTML with both a desktop and a smartphone user-agent, manually
following and SSRF-validating every redirect hop. Collects status codes,
final URLs, redirect hops, and the Vary / X-Robots-Tag headers needed by
the mobile-redirect, content-parity and dynamic-serving rules.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx

from app.core.logger import logger

from ..collectors.ssrf import SSRFError, validate_redirect, validate_url
from ..constants import (
    ALLOWED_PORTS,
    DEFAULT_MAX_HTML_SIZE,
    DEFAULT_MAX_REDIRECTS,
    DEFAULT_MAX_REQUESTS_PER_PAGE,
    DESKTOP_USER_AGENT,
    SMARTPHONE_USER_AGENT,
)
from ..models import RawFetch


@dataclass
class FetchResult:
    """Outcome of fetching one URL with one user-agent."""

    fetch: RawFetch


class HttpCollector:
    """Collects raw HTML + headers for desktop and smartphone user-agents.

    Redirects are followed manually so every hop can be SSRF-validated.
    Response bodies are capped at ``max_html_size``.
    """

    def __init__(
        self,
        config: Any,
        client: httpx.AsyncClient | None = None,
    ):
        self.config = config
        self._owns_client = client is None
        self._client = client

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.config.request_timeout,
                follow_redirects=False,
                headers={"Accept-Language": "en-US,en;q=0.9"},
            )
        return self._client

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    # ── Public API ─────────────────────────────────────────────────────

    async def fetch_both(self, url: str) -> tuple[RawFetch, RawFetch]:
        """Fetch a URL with desktop and smartphone user-agents.

        Returns ``(desktop_fetch, mobile_fetch)``. Each ``RawFetch`` is
        populated even on error (``error`` set, ``evaluated=False``).
        """
        desktop = await self._fetch_one(url, self.config.desktop_user_agent)
        mobile = await self._fetch_one(url, self.config.smartphone_user_agent)
        return desktop, mobile

    # ── Internals ──────────────────────────────────────────────────────

    async def _fetch_one(self, url: str, user_agent: str) -> RawFetch:
        fetch = RawFetch(url=url, ua=user_agent)
        try:
            validated = validate_url(url)
        except SSRFError as exc:
            fetch.error = str(exc)
            fetch.evaluated = False
            logger.warning("SSRF rejected URL %s (%s): %s", url, user_agent, exc)
            return fetch

        try:
            client = await self._get_client()
            response, hops = await self._follow_redirects(client, validated, user_agent)
            fetch.status_code = response.status_code
            fetch.final_url = str(response.url)
            fetch.redirect_hops = hops
            headers = {k.lower(): v for k, v in response.headers.items()}
            fetch.headers = headers
            fetch.vary = headers.get("vary", "")
            fetch.x_robots_tag = headers.get("x-robots-tag", "")
            body = response.content
            if len(body) > self.config.max_html_size:
                fetch.error = (
                    f"HTML body exceeds {self.config.max_html_size} bytes "
                    f"({len(body)}); truncated"
                )
                body = body[: self.config.max_html_size]
            fetch.html = body.decode("utf-8", errors="replace")
            fetch.html_size = len(body)
            fetch.evaluated = True
        except SSRFError as exc:
            fetch.error = str(exc)
            fetch.evaluated = False
            logger.warning("SSRF rejected redirect for %s (%s): %s", url, user_agent, exc)
        except httpx.TimeoutException as exc:
            fetch.error = f"Request timed out: {exc}"
            fetch.evaluated = False
            logger.warning("Fetch timed out for %s (%s): %s", url, user_agent, exc)
        except httpx.RequestError as exc:
            fetch.error = f"Request failed: {exc}"
            fetch.evaluated = False
            logger.warning("Fetch failed for %s (%s): %s", url, user_agent, exc)
        except Exception as exc:  # noqa: BLE001
            fetch.error = f"Unexpected error: {exc}"
            fetch.evaluated = False
            logger.exception("Unexpected error fetching %s (%s)", url, user_agent)

        return fetch

    async def _follow_redirects(
        self,
        client: httpx.AsyncClient,
        url: str,
        user_agent: str,
    ) -> tuple[httpx.Response, list[dict[str, Any]]]:
        """Manually follow redirects, validating every hop via SSRF.

        Returns the final response and the list of redirect hops.
        """
        hops: list[dict[str, Any]] = []
        current_url = url
        requests = 0

        for _ in range(self.config.max_redirects + 1):
            requests += 1
            if requests > self.config.max_requests_per_page:
                raise SSRFError("Too many requests per page")

            response = await client.get(
                current_url,
                headers={"User-Agent": user_agent},
            )
            hop = {
                "url": current_url,
                "status": response.status_code,
            }
            hops.append(hop)

            if response.status_code not in (301, 302, 303, 307, 308):
                return response, hops

            location = response.headers.get("location") or response.headers.get("Location")
            if not location:
                return response, hops

            next_url = validate_redirect(location, current_url)
            hops[-1]["redirect_to"] = next_url
            current_url = next_url

        raise SSRFError(f"Too many redirects (>{self.config.max_redirects})")


__all__ = ["FetchResult", "HttpCollector"]
