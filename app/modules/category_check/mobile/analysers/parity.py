"""
Content parity analyser — pure helpers for comparing desktop vs mobile
page content (title, description, H1, canonical, robots, word count,
internal links, JSON-LD types).
"""
from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlsplit


def normalize_whitespace(value: str | None) -> str:
    """Collapse runs of whitespace and trim."""
    if not value:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def values_match(a: str | None, b: str | None) -> bool:
    """Compare two strings after whitespace normalisation."""
    return normalize_whitespace(a) == normalize_whitespace(b)


def extract_jsonld_types(structured_data: list[dict[str, Any]]) -> list[str]:
    """Extract @type values from JSON-LD structured data."""
    types: list[str] = []
    for item in structured_data or []:
        if not isinstance(item, dict):
            continue
        t = item.get("@type")
        if isinstance(t, str):
            types.append(t)
        elif isinstance(t, list):
            types.extend(x for x in t if isinstance(x, str))
    return types


def robots_blocks_indexing(robots_meta: str | None) -> bool:
    """True when robots meta contains noindex or nofollow."""
    if not robots_meta:
        return False
    lower = str(robots_meta).lower()
    return "noindex" in lower or "nofollow" in lower


def parity_delta(desktop: int, mobile: int) -> float:
    """Fractional drop from desktop to mobile (0.0 = equal, 1.0 = mobile empty)."""
    if desktop <= 0:
        return 0.0
    drop = desktop - mobile
    if drop <= 0:
        return 0.0
    return round(drop / desktop, 4)


def extract_signals(html: str | None, url: str = "") -> dict[str, Any]:
    """Extract content-parity signals from HTML using BeautifulSoup.

    Returns title, description, h1, canonical, robots_meta, word_count,
    internal_links_count, jsonld_types. Safe on empty/invalid HTML.
    """
    signals: dict[str, Any] = {
        "title": "",
        "description": "",
        "h1": "",
        "canonical": "",
        "robots_meta": "",
        "word_count": 0,
        "internal_links_count": 0,
        "jsonld_types": [],
    }
    if not html:
        return signals
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return signals

    try:
        title_tag = soup.find("title")
        signals["title"] = title_tag.get_text().strip() if title_tag else ""
    except Exception:
        pass

    try:
        desc = soup.find("meta", attrs={"name": re.compile(r"^description$", re.IGNORECASE)})
        signals["description"] = str(desc.get("content", "")).strip() if desc else ""
    except Exception:
        pass

    try:
        h1 = soup.find("h1")
        signals["h1"] = h1.get_text().strip() if h1 else ""
    except Exception:
        pass

    try:
        canon = soup.find("link", attrs={"rel": re.compile(r"canonical", re.IGNORECASE)})
        href = canon.get("href") if canon and canon.get("href") else ""
        if href:
            from urllib.parse import urljoin
            href = urljoin(url, href)
        signals["canonical"] = href
    except Exception:
        pass

    try:
        robots = soup.find("meta", attrs={"name": re.compile(r"^robots$", re.IGNORECASE)})
        signals["robots_meta"] = str(robots.get("content", "")).strip() if robots else ""
    except Exception:
        pass

    try:
        for el in soup(["script", "style", "noscript", "nav", "svg", "iframe"]):
            el.decompose()
        text = soup.get_text(separator=" ", strip=True)
        text = re.sub(r"\s+", " ", text).strip()
        signals["word_count"] = len(text.split()) if text else 0
    except Exception:
        pass

    try:
        host = urlsplit(url).hostname or ""
        internal = 0
        for a in soup.find_all("a", href=True):
            href = str(a.get("href", "")).strip()
            if not href or href.startswith(("javascript:", "mailto:", "tel:", "data:", "#")):
                continue
            resolved = urljoin(url, href)
            try:
                if urlsplit(resolved).hostname == host:
                    internal += 1
            except ValueError:
                continue
        signals["internal_links_count"] = internal
    except Exception:
        pass

    try:
        signals["jsonld_types"] = extract_jsonld_types(
            [
                item
                for script in soup.find_all(
                    "script", attrs={"type": re.compile(r"^application/ld\+json$", re.IGNORECASE)}
                )
                for item in _parse_jsonld(script.get_text().strip())
            ]
        )
    except Exception:
        pass

    return signals


def _parse_jsonld(content: str) -> list[dict[str, Any]]:
    if not content:
        return []
    try:
        data = json.loads(content)
    except (json.JSONDecodeError, ValueError):
        return []
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    return []


__all__ = [
    "extract_jsonld_types",
    "extract_signals",
    "normalize_whitespace",
    "parity_delta",
    "robots_blocks_indexing",
    "values_match",
]
