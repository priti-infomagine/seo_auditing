"""
Stylesheet collector for the mobile-friendly check module.

Discovers linked and inline CSS from HTML (``link rel=stylesheet`` incl. the
``media`` attribute, inline ``<style>`` blocks, and ``@import`` rules to a
max depth of 2), fetches each unique stylesheet once keyed by content hash,
and applies the configurable size/count/total-bytes caps.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from app.core.logger import logger

from ..collectors.ssrf import SSRFError, validate_css_url
from ..constants import (
    DEFAULT_MAX_CSS_COUNT,
    DEFAULT_MAX_CSS_SIZE,
    DEFAULT_MAX_CSS_TOTAL_BYTES,
)
from ..models import CollectedData, CssSheet


_IMPORT_RE = re.compile(r"@import\s+(?:url\(['\"]?([^)'\"]+)['\"]?|['\"]([^'\"]+)['\"])", re.IGNORECASE)
_MEDIA_RE = re.compile(r"\bmedia\s*=\s*[\"']([^\"']*)[\"']", re.IGNORECASE)


@dataclass
class CssCollectionResult:
    sheets: list[CssSheet] = field(default_factory=list)
    total_bytes: int = 0
    truncated: bool = False


class CssCollector:
    """Collects and deduplicates stylesheets for one page."""

    def __init__(
        self,
        http: Any,
        config: Any,
        max_depth: int = 2,
    ):
        self.http = http
        self.config = config
        self.max_depth = max_depth

    async def collect(
        self,
        html: str,
        base_url: str,
        user_agent: str | None = None,
    ) -> CssCollectionResult:
        """Discover + fetch stylesheets referenced by ``html``.

        Returns sheets in discovery order, deduplicated by content hash.
        """
        result = CssCollectionResult()
        seen_hashes: set[str] = set()
        queue: list[tuple[str, str, int, bool]] = []  # (url, media, depth, imported)

        # ── Seed: linked stylesheets + inline <style> ──────────────────
        try:
            soup = BeautifulSoup(html, "html.parser")
        except Exception:
            soup = None

        if soup:
            for link in soup.find_all("link"):
                rel = (link.get("rel") or [])
                if isinstance(rel, str):
                    rel = [rel]
                if "stylesheet" not in [r.lower() for r in rel]:
                    continue
                href = link.get("href")
                if not href:
                    continue
                media = str(link.get("media") or "").strip()
                try:
                    abs_url = validate_css_url(href, base_url)
                except SSRFError as exc:
                    logger.debug("CSS URL rejected by SSRF: %s (%s)", href, exc)
                    continue
                queue.append((abs_url, media, 0, False))

            for style in soup.find_all("style"):
                content = style.string or style.get_text() or ""
                if not content.strip():
                    continue
                content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
                if content_hash in seen_hashes:
                    continue
                seen_hashes.add(content_hash)
                media = str(style.get("media") or "").strip()
                result.sheets.append(
                    CssSheet(
                        url=base_url,
                        content_hash=content_hash,
                        media=media,
                        content=content,
                        imported=False,
                    )
                )

        # ── BFS: fetch linked sheets, follow @import (depth ≤ max_depth) ─
        while queue:
            sheet_url, media, depth, imported = queue.pop(0)
            if len(result.sheets) >= self._max_css_count():
                break
            try:
                sheet = await self._fetch_sheet(sheet_url, media, imported, user_agent)
            except SSRFError as exc:
                logger.debug("SSRF rejected stylesheet %s: %s", sheet_url, exc)
                continue
            except Exception as exc:  # noqa: BLE001
                logger.debug("Stylesheet fetch failed %s: %s", sheet_url, exc)
                result.sheets.append(
                    CssSheet(
                        url=sheet_url,
                        content_hash="",
                        media=media,
                        imported=imported,
                        error=str(exc),
                        evaluated=False,
                    )
                )
                continue

            if sheet is None:
                continue
            content_hash = sheet.content_hash
            if content_hash in seen_hashes:
                continue
            seen_hashes.add(content_hash)
            result.sheets.append(sheet)
            result.total_bytes += len(sheet.content or "")
            if result.total_bytes > self._max_css_total_bytes():
                result.truncated = True
                break

            # Follow @import (depth limited).
            if depth < self.max_depth and sheet.content:
                for imported_url in self._extract_imports(sheet.content, sheet_url):
                    try:
                        abs_import = validate_css_url(imported_url, sheet_url)
                    except SSRFError:
                        continue
                    queue.append((abs_import, media, depth + 1, True))

        return result

    # ── Helpers ────────────────────────────────────────────────────────

    async def _fetch_sheet(
        self,
        url: str,
        media: str,
        imported: bool,
        user_agent: str | None,
    ) -> CssSheet | None:
        try:
            validated = validate_css_url(url, url)
        except SSRFError:
            return None
        # Reuse the HTTP collector's redirect-following + SSRF validation.
        fetch = await self.http._fetch_one(validated, user_agent or self.http.config.desktop_user_agent)
        if not fetch.evaluated or not fetch.html:
            return CssSheet(
                url=url,
                content_hash="",
                media=media,
                imported=imported,
                error=fetch.error or "empty stylesheet",
                evaluated=False,
            )
        content = fetch.html
        if len(content) > self._max_css_size():
            content = content[: self._max_css_size()]
        content_hash = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()
        return CssSheet(
            url=url,
            content_hash=content_hash,
            media=media,
            content=content,
            imported=imported,
            evaluated=True,
        )

    @staticmethod
    def _extract_imports(css_text: str, base_url: str) -> list[str]:
        imports: list[str] = []
        for match in _IMPORT_RE.finditer(css_text):
            href = match.group(1) or match.group(2)
            if not href:
                continue
            imports.append(urljoin(base_url, href))
        return imports

    def _max_css_size(self) -> int:
        return int(getattr(self.config, "max_css_size", DEFAULT_MAX_CSS_SIZE))

    def _max_css_count(self) -> int:
        return int(getattr(self.config, "max_css_count", DEFAULT_MAX_CSS_COUNT))

    def _max_css_total_bytes(self) -> int:
        return int(getattr(self.config, "max_css_total_bytes", DEFAULT_MAX_CSS_TOTAL_BYTES))


__all__ = ["CssCollectionResult", "CssCollector"]
