"""Local fallbacks for optional vendor scripts used by the GEO service.

The GEO service prefers vendored scripts under ``vendor/claude-seo/scripts``
when they are present.  When that vendor directory is unavailable (for example
in a minimal checkout or a test environment), this module provides compatible
implementations so imports and page parsing still work.

The fallback crawler intentionally raises a clear error: reimplementing the full
vendor crawler is out of scope and risky.  Callers can monkeypatch or provide
the real vendor crawler when a full audit is required.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup

MAX_PAGE_BYTES = 2_000_000


def _flatten_schema(value: Any) -> list[dict[str, Any]]:
    """Flatten JSON-LD (@graph/lists/nested objects) into entity dictionaries."""
    entities: list[dict[str, Any]] = []
    if isinstance(value, dict):
        if "@graph" in value and isinstance(value["@graph"], list):
            for item in value["@graph"]:
                entities.extend(_flatten_schema(item))
            return entities
        if "@type" in value or "name" in value:
            entities.append(value)
        for key, item in value.items():
            if key in {"@graph", "@context", "@id"}:
                continue
            entities.extend(_flatten_schema(item))
    elif isinstance(value, list):
        for item in value:
            entities.extend(_flatten_schema(item))
    # De-duplicate by identity while preserving order.
    seen: set[int] = set()
    unique: list[dict[str, Any]] = []
    for entity in entities:
        if id(entity) in seen:
            continue
        seen.add(id(entity))
        unique.append(entity)
    return unique


def parse_html(html: str, base_url: str = "") -> dict[str, Any]:
    """Parse an HTML string into the shape consumed by the GEO service.

    Returns a dictionary with ``title``, ``meta_description``, ``word_count``,
    ``heading_outline``, ``schema``, ``links.external``, ``images_summary``,
    and ``hidden_text`` keys.
    """
    soup = BeautifulSoup(html or "", "html.parser")

    # Extract JSON-LD before removing non-content nodes (scripts are not visible text).
    schema: list[dict[str, Any]] = []
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or ""
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        schema.extend(_flatten_schema(data))

    for node in soup.select("script, style, noscript, template, [hidden], [aria-hidden='true']"):
        node.decompose()

    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    meta_tag = soup.find("meta", attrs={"name": "description"})
    meta_description = meta_tag.get("content", "") if meta_tag else ""

    heading_outline = []
    for heading in soup.find_all(re.compile(r"^h[1-6]$")):
        try:
            level = int(heading.name[1])
        except (ValueError, IndexError):
            level = 0
        heading_outline.append({
            "tag": heading.name,
            "level": level,
            "text": heading.get_text(" ", strip=True)[:300],
        })

    base_netloc = urlparse(base_url).netloc
    external_links = []
    for anchor in soup.find_all("a", href=True):
        href = anchor.get("href", "")
        netloc = urlparse(href).netloc
        if netloc and netloc != base_netloc:
            external_links.append(href)

    images = soup.find_all("img")
    images_summary = {
        "content": {
            "total": len(images),
            "with_alt": sum(1 for image in images if image.get("alt")),
            "without_alt": sum(1 for image in images if not image.get("alt")),
        }
    }

    # Best-effort hidden AI directive detection; the vendor parser may be richer.
    hidden_text = {"ai_directives": []}
    for meta in soup.find_all("meta", attrs={"name": re.compile(r"^(ai-agent|llms|googlebot|gptbot)$", re.I)}):
        content = (meta.get("content") or "").strip()
        if content:
            hidden_text["ai_directives"].append({"name": meta.get("name"), "content": content[:500]})

    visible_text = soup.get_text(" ", strip=True)
    return {
        "title": title[:300],
        "meta_description": meta_description[:500],
        "word_count": len(re.findall(r"\b[\w'-]+\b", visible_text)),
        "heading_outline": heading_outline[:100],
        "schema": schema[:100],
        "links": {"external": external_links[:500]},
        "images_summary": images_summary,
        "hidden_text": hidden_text,
    }


def normalize_url(url: str) -> str:
    """Normalize a URL for page lookup keys (scheme/host lowercase, no fragment)."""
    if not url:
        return ""
    parsed = urlparse(url)
    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/")
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), path, parsed.params, parsed.query, ""))


def crawl_site(start_url: str, **kwargs: Any) -> dict[str, Any]:
    """Raise a clear error when the real vendor crawler is not available.

    The GEO service requires the vendored crawler for full audits.  This
    fallback exists so imports and parsing still work in minimal environments.
    """
    raise RuntimeError(
        "Vendor crawl scripts are unavailable; provide vendor/claude-seo/scripts "
        "or inject a crawler implementation before running a full GEO audit."
    )


def audit(start_url: str, **kwargs: Any) -> dict[str, Any]:
    """Minimal agent-readiness stub when the vendor agentic checker is unavailable."""
    return {"url": start_url, "checks": [], "error": "vendor agentic checker unavailable"}


def decode_body(body: bytes | str, content_type: str = "") -> str:
    """Decode a response body using the charset in ``content_type`` when possible."""
    if isinstance(body, str):
        return body
    charset = "utf-8"
    match = re.search(r"charset=([\w-]+)", content_type or "", re.I)
    if match:
        charset = match.group(1)
    try:
        return body.decode(charset, errors="replace")
    except (LookupError, AttributeError):
        return body.decode("utf-8", errors="replace")


def read_bounded_until(response: Any, max_bytes: int, deadline: float) -> tuple[bytes, None, bool]:
    """Read an httpx stream response up to ``max_bytes`` or ``deadline``.

    Returns ``(body, _ignored, timed_out)`` to match the vendor helper contract.
    """
    chunks: list[bytes] = []
    total = 0
    timed_out = False
    try:
        for chunk in response.iter_bytes(chunk_size=65536):
            chunks.append(chunk)
            total += len(chunk)
            if total >= max_bytes:
                break
            if time.monotonic() >= deadline:
                timed_out = True
                break
    except Exception:  # noqa: BLE001
        timed_out = True
    return b"".join(chunks)[:max_bytes], None, timed_out


def safe_requests_get(url: str, **kwargs: Any) -> Any:
    """Minimal httpx GET wrapper used by the GEO service fetcher."""
    kwargs.setdefault("timeout", 15)
    kwargs.setdefault("allow_redirects", False)
    kwargs.setdefault("stream", False)
    return httpx.get(url, **kwargs)