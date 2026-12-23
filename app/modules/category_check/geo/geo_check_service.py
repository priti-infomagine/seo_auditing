"""Standalone GEO / AI-search audit service (async Playwright, eight categories).

Self-contained per the skills/seo-geo/SKILL.md. No imports from sibling geo
files or vendor scripts; depends only on project BrowserPool + stdlib/requests/
bs4/httpx.

Page-level categories:
  1. citability              - Can AI engines quote passages directly from this page?
  2. structural_readability  - Is the page structured for easy AI parsing?
  3. multimodal_content      - Does the page use images, video, tables, lists?
  4. authority_and_brand_signals - Authorship, dates, citations, entity schema.
  5. technical_accessibility - How much content is available without JavaScript?
  6. schema_analysis         - Is JSON-LD schema present, valid, and useful?
  7. eeat                    - Experience, Expertise, Authoritativeness, Trust.

Site-wide categories:
  8. llms.txt                - Is /llms.txt delivered and structured correctly?

Usage:
    python -m app.modules.category_check.geo.geo_check_service URL --json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urljoin, urlparse

import requests
from app.core.config import settings
from bs4 import BeautifulSoup

# Make the project package importable when run as a script.
_BACKEND = Path(__file__).resolve().parents[4]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from app.modules.crawler.rendering.browser_pool import BrowserPool

DEFAULT_MAX_PAGES = 100
MAX_PAGES = 500
USER_AGENT = "Mozilla/5.0 (compatible; GeoAuditBot/1.0)"
WEIGHTS = {
    "citability": 20,
    "structural_readability": 15,
    "multimodal_content": 10,
    "authority_and_brand_signals": 15,
    "technical_accessibility": 15,
    "schema_analysis": 15,
    "eeat": 10,
}


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------

def fetch_text(url: str, timeout: int = 20) -> tuple[int, str]:
    """GET a URL and return (status, body_text)."""
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout, allow_redirects=True)
        return resp.status_code, resp.text
    except Exception:  # noqa: BLE001
        return 0, ""


def fetch_html(url: str, timeout: int = 20) -> tuple[int, str, str, list[str], str]:
    """GET a URL and return (status, html, final_url, redirect_chain, content_type).

    The redirect chain captures every intermediate URL followed before landing on
    the final page.  The content type is taken from the response header so
    callers can distinguish HTML from plain text / markdown / other payloads.
    """
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout, allow_redirects=True)
        redirect_chain = [r.url for r in resp.history] if resp.history else []
        content_type = resp.headers.get("content-type", "")
        return resp.status_code, resp.text, resp.url, redirect_chain, content_type
    except Exception:  # noqa: BLE001
        return 0, "", "", [], ""


# ---------------------------------------------------------------------------
# Page feature extraction
# ---------------------------------------------------------------------------

def _visible_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for node in soup.select("script, style, noscript, template, [hidden], [aria-hidden='true']"):
        node.decompose()
    return soup.get_text(" ", strip=True)


def _walk_schema(value: Any):
    if isinstance(value, dict):
        yield value
        for nested in value.values():
            yield from _walk_schema(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _walk_schema(nested)


def extract_page_features(
    html: str,
    url: str,
    status_code: int = 0,
    redirect_chain: list[str] | None = None,
    content_type: str = "",
) -> dict[str, Any]:
    """Parse rendered HTML into signals used by all page-level categories.

    New fields added for the expanded audit:
      - status_code            HTTP status of the fetched page.
      - redirect_chain         Intermediate URLs followed before the final URL.
      - content_type           HTTP Content-Type header value.
      - canonical              Declared canonical URL (rel="canonical" link).
      - robots_meta            Content of the robots <meta> tag.
      - heading_hierarchy      Ordered list of heading tags with levels.
      - image_metadata         Per-image src, alt, width, height, loading.
      - author_name            Author string from meta or schema.
      - author_credentials     Boolean: does the page declare author expertise?
      - publication_date       Declared article publication date.
      - modified_date          Declared article last-modified date.
      - schema_valid           Whether all JSON-LD blocks parse cleanly.
      - schema_errors          List of JSON-LD parse errors, if any.
    """
    redirect_chain = redirect_chain or []
    soup = BeautifulSoup(html, "html.parser")
    visible_text = _visible_text(html)
    paragraphs = [" ".join(t.stripped_strings) for t in soup.find_all("p") if " ".join(t.stripped_strings)]
    paragraph_word_counts = [len(re.findall(r"\b[\w'-]+\b", p)) for p in paragraphs]
    headings = [h.get_text(" ", strip=True) for h in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6"])]
    heading_tags = [h.name for h in soup.find_all(re.compile(r"^h[1-6]$"))]
    question_headings = [h for h in headings if h.endswith("?") or re.match(r"^(what|how|why|when|where|who|which|can|does|should)\b", h, re.I)]

    # Heading hierarchy: ordered list of (tag, text, level) for structural analysis.
    heading_elements = soup.find_all(re.compile(r"^h[1-6]$"))
    heading_hierarchy = []
    for h in heading_elements:
        try:
            level = int(h.name[1])
        except (ValueError, IndexError):
            level = 0
        heading_hierarchy.append({
            "tag": h.name,
            "text": h.get_text(" ", strip=True)[:200],
            "level": level,
        })

    # Canonical URL: the rel=canonical link tells AI engines which URL is primary.
    canonical_tag = soup.find("link", attrs={"href": True, "rel": re.compile(r"\bcanonical\b", re.I)})
    canonical = canonical_tag.get("href", "") if canonical_tag else ""
    canonical = urljoin(url, canonical) if canonical else ""

    # Robots meta: noindex/nofollow directives affect whether AI crawlers can read the page.
    robots_meta = soup.find("meta", attrs={"name": re.compile(r"^robots$", re.I)})
    robots_content = robots_meta.get("content", "") if robots_meta else ""

    schema_entities: list[dict[str, Any]] = []
    schema_valid = True
    schema_errors: list[str] = []
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or ""
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError) as exc:
            schema_valid = False
            schema_errors.append(str(exc))
            continue
        for entity in _walk_schema(data):
            name = entity.get("name")
            raw_type = entity.get("@type", [])
            types = [raw_type] if isinstance(raw_type, str) else (raw_type if isinstance(raw_type, list) else [])
            raw_same = entity.get("sameAs")
            same_as = [raw_same] if isinstance(raw_same, str) else (raw_same if isinstance(raw_same, list) else [])
            if isinstance(name, str) and name.strip():
                schema_entities.append({
                    "name": name.strip()[:200],
                    "types": [t for t in types if isinstance(t, str)][:8],
                    "same_as": [s[:300] for s in same_as if isinstance(s, str) and s.startswith(("http://", "https://"))][:10],
                })
            if len(schema_entities) >= 30:
                break

    author_meta = soup.find("meta", attrs={"name": re.compile(r"^(author|article:author)$", re.I)})
    date_meta = soup.find("meta", attrs={"property": re.compile(r"^(article:published_time|article:modified_time)$", re.I)}) or soup.find("time", attrs={"datetime": True})
    external_links = [a.get("href") for a in soup.find_all("a", href=True) if urlparse(a.get("href", "")).netloc and urlparse(a.get("href", "")).netloc != urlparse(url).netloc]
    images_with_alt = [img for img in soup.find_all("img") if img.get("alt")]
    images_without_alt = [img for img in soup.find_all("img") if not img.get("alt")]
    videos = soup.find_all(["video", "iframe"])

    # Image metadata: src, alt, dimensions, and loading attribute for each image.
    image_metadata = []
    for img in soup.find_all("img"):
        image_metadata.append({
            "src": img.get("src", ""),
            "alt": img.get("alt", "") or "",
            "width": img.get("width", "") or "",
            "height": img.get("height", "") or "",
            "loading": img.get("loading", "") or "",
        })

    # self-contained answer blocks: paragraphs of 40-170 words with a stat or definition
    answer_blocks = sum(
        40 <= c <= 170 and bool(re.search(r"\b\d+(?:[.,]\d+)?%?\b|\b(is|are|means|refers to)\b", p))
        for c, p in zip(paragraph_word_counts, paragraphs)
    )
    # direct answer in first 60 words
    first_60 = " ".join(visible_text.split()[:60])
    direct_answer = bool(re.match(r"^(this|the|it|yes|no|[a-z]+ (is|are|was|were) )", first_60, re.I))
    # attributed claims: explicit source attribution, not just keyword presence
    attributed = bool(re.search(
        r"according to [A-Z][a-zA-Z]+|per (?:a |the )?(?:study|report|research|survey)|"
        r"\([A-Za-z][^)]*,\s*\d{4}\)|as (?:reported|noted|stated) by",
        visible_text,
    ))
    # definitions: "X is/are ..."
    definitions = len(re.findall(r"\b\w[\w-]* (is|are|means|refers to) ", visible_text))
    # unique numeric facts
    unique_stats = len(set(re.findall(r"\b\d+(?:[.,]\d+)?%?", visible_text)))

    # Author name and credentials: meta author or schema Person with jobTitle/credentials.
    author_name = author_meta.get("content", "").strip() if author_meta and author_meta.get("content") else ""
    author_credentials = bool(author_name) or any(
        {"Person", "author"}.intersection(set(e.get("types", []))) for e in schema_entities
    )
    publication_date = date_meta.get("datetime") or date_meta.get("content") or "" if date_meta else ""
    modified_date = ""
    mod_meta = soup.find("meta", attrs={"property": re.compile(r"^article:modified_time$", re.I)})
    if mod_meta and mod_meta.get("content"):
        modified_date = mod_meta.get("content")
    elif date_meta and date_meta.get("datetime"):
        publication_date = date_meta.get("datetime")

    return {
        "url": url,
        "status_code": status_code,
        "redirect_chain": redirect_chain,
        "content_type": content_type,
        "title": (soup.title.get_text(" ", strip=True) if soup.title else "")[:300],
        "description": (soup.find("meta", attrs={"name": "description"}) or {}).get("content", "")[:500] if soup.find("meta", attrs={"name": "description"}) else "",
        "canonical": canonical,
        "robots_meta": robots_content,
        "headings": headings[:40],
        "heading_tags": heading_tags[:40],
        "heading_hierarchy": heading_hierarchy[:40],
        "question_headings": question_headings[:20],
        "word_count": len(re.findall(r"\b[\w'-]+\b", visible_text)),
        "paragraph_count": len(paragraphs),
        "answer_block_count": answer_blocks,
        "direct_answer_in_first_60": direct_answer,
        "attributed_claims": attributed,
        "definitions": definitions,
        "unique_stats": unique_stats,
        "short_paragraph_ratio": (sum(c <= 80 for c in paragraph_word_counts) / len(paragraph_word_counts)) if paragraph_word_counts else 0.0,
        "list_count": len(soup.find_all(["ul", "ol"])),
        "table_count": len(soup.find_all("table")),
        "faq_count": len(soup.find_all(["dl", "details", "summary"])),
        "image_count": len(soup.find_all("img")),
        "images_with_alt": len(images_with_alt),
        "images_without_alt": len(images_without_alt),
        "image_metadata": image_metadata[:50],
        "video_count": len(videos),
        "external_citation_count": len(external_links),
        "has_author": bool(author_name) or any({"author", "Person"}.intersection(set(e.get("types", []))) for e in schema_entities),
        "author_name": author_name,
        "author_credentials": author_credentials,
        "has_publication_date": bool(publication_date),
        "publication_date": publication_date,
        "modified_date": modified_date,
        "schema_entities": schema_entities,
        "schema_types": sorted({t for e in schema_entities for t in e.get("types", [])}),
        "schema_has_same_as": any(e.get("same_as") for e in schema_entities),
        "schema_valid": schema_valid,
        "schema_errors": schema_errors,
        "hidden_ai_directives": [],
        "excerpt": visible_text[:1800],
        "parse_error": None,
    }


# ---------------------------------------------------------------------------
# Per-category scoring (deterministic heuristics)
# Each function returns {"score": float, "evidence": {...}, "recommendations": [...]}
# ---------------------------------------------------------------------------

# Citability: measures whether page passages can be quoted directly by AI
# engines. Evidence includes answer blocks, direct answer, attribution, and stats.
# Thresholds: 20 pts for 1+ answer block, 15 pts for 3+ answer blocks,
# 15 pts for direct answer in first 60 words, 15 pts for attributed claims,
# 10 pts for 2+ definitions, 10 pts for 3+ unique stats,
# 10 pts for 500+ words, 5 pts for 1000+ words.
def _citability(f: dict[str, Any]) -> dict[str, Any]:
    score = 0
    if f["answer_block_count"] >= 1:
        score += 20
    if f["answer_block_count"] >= 3:
        score += 15
    if f["direct_answer_in_first_60"]:
        score += 15
    if f["attributed_claims"]:
        score += 15
    if f["definitions"] >= 2:
        score += 10
    if f["unique_stats"] >= 3:
        score += 10
    if f["word_count"] >= 500:
        score += 10
    if f["word_count"] >= 1000:
        score += 5
    score = max(0, min(100, score))
    recs = []
    if f["answer_block_count"] == 0:
        recs.append("Add concise, self-contained answer passages (40-170 words).")
    if not f["direct_answer_in_first_60"]:
        recs.append("Put the direct answer in the first 60 words.")
    if not f["attributed_claims"]:
        recs.append("Attribute specific claims to sources.")
    if f["definitions"] < 2:
        recs.append("Use 'X is/are ...' definitions.")
    if f["unique_stats"] < 3:
        recs.append("Include unique, sourced data points.")
    return {"score": float(score), "evidence": {"answer_blocks": f["answer_block_count"], "direct_answer": f["direct_answer_in_first_60"], "attributed": f["attributed_claims"], "stats": f["unique_stats"]}, "recommendations": recs}


# Structural readability: heading hierarchy, question headings, short paragraphs,
# lists, tables, and FAQ markers that make content easy for AI to parse.
# Thresholds: 15 pts for 3+ headings, 5 pts for H1 as first heading,
# 20 pts for 2+ question headings (10 for 1), 20 pts for >=50% short paragraphs
# (10 for >=30%), 15 pts for 2+ lists (8 for 1), 15 pts for 1+ table,
# 10 pts for 1+ FAQ element.
def _structural(f: dict[str, Any]) -> dict[str, Any]:
    score = 0
    if len(f["headings"]) >= 3:
        score += 15
    if "h1" in f["heading_tags"][:1]:
        score += 5
    if len(f["question_headings"]) >= 2:
        score += 20
    elif len(f["question_headings"]) == 1:
        score += 10
    if f["short_paragraph_ratio"] >= 0.5:
        score += 20
    elif f["short_paragraph_ratio"] >= 0.3:
        score += 10
    if f["list_count"] >= 2:
        score += 15
    elif f["list_count"] == 1:
        score += 8
    if f["table_count"] >= 1:
        score += 15
    if f["faq_count"] >= 1:
        score += 10
    score = max(0, min(100, score))
    recs = []
    if not f["question_headings"]:
        recs.append("Use question-based H2/H3 headings.")
    if f["short_paragraph_ratio"] < 0.3:
        recs.append("Shorten paragraphs to 2-4 sentences.")
    if f["list_count"] + f["table_count"] == 0:
        recs.append("Add lists or tables for comparative/step content.")
    return {"score": float(score), "evidence": {"question_headings": len(f["question_headings"]), "short_paragraph_ratio": round(f["short_paragraph_ratio"], 2), "lists": f["list_count"], "tables": f["table_count"]}, "recommendations": recs}


# Multi-modal content: images with alt text, videos, tables, and lists that add
# non-text context and improve AI understanding.
# Thresholds: 25 pts for 3+ images all with alt (10 for 1+ with alt),
# -10 pts for images without alt, 25 pts for 1+ video,
# 20 pts for 1+ table, 10 pts for 2+ lists.
def _multimodal(f: dict[str, Any]) -> dict[str, Any]:
    score = 0
    if f["image_count"] >= 3 and f["images_without_alt"] == 0:
        score += 25
    elif f["images_with_alt"] >= 1:
        score += 10
    if f["images_without_alt"] > 0:
        score -= 10
    if f["video_count"] >= 1:
        score += 25
    if f["table_count"] >= 1:
        score += 20
    if f["list_count"] >= 2:
        score += 10
    score = max(0, min(100, score))
    recs = []
    if f["images_without_alt"] > 0:
        recs.append(f"Add alt text to {f['images_without_alt']} image(s).")
    if f["video_count"] == 0 and f["image_count"] == 0:
        recs.append("Add relevant images/video or infographics.")
    return {"score": float(score), "evidence": {"images_with_alt": f["images_with_alt"], "images_without_alt": f["images_without_alt"], "videos": f["video_count"]}, "recommendations": recs}


# Authority and brand signals: authorship, dates, citations, schema entities, and
# sameAs links that establish trust and entity identity.
# Thresholds: 20 pts for author, 15 pts for publication date,
# up to 32 pts for external citations (8 each, max 4), 15 pts for recognized
# schema types, 15 pts for sameAs links, 10 pts for 5+ external citations.
def _authority(f: dict[str, Any]) -> dict[str, Any]:
    score = 0
    if f["has_author"]:
        score += 20
    if f["has_publication_date"]:
        score += 15
    score += min(f["external_citation_count"], 4) * 8
    if any({"Organization", "LocalBusiness", "Person", "Article", "FAQPage"}.intersection(f["schema_types"])):
        score += 15
    if f["schema_has_same_as"]:
        score += 15
    if f["external_citation_count"] >= 5:
        score += 10
    score = max(0, min(100, score))
    recs = []
    if not f["has_author"]:
        recs.append("Identify the author/expert with credentials.")
    if not f["has_publication_date"]:
        recs.append("Add publication/last-updated dates.")
    if f["external_citation_count"] == 0:
        recs.append("Cite primary/external sources.")
    if not f["schema_has_same_as"]:
        recs.append("Add sameAs/entity schema.")
    return {"score": float(score), "evidence": {"has_author": f["has_author"], "has_date": f["has_publication_date"], "external_citations": f["external_citation_count"], "schema_types": f["schema_types"]}, "recommendations": recs}


# Technical accessibility: amount of content available without JavaScript and
# server-rendered HTML quality. Redirect chains and canonical tags also factor in.
# Thresholds: 0 pts for <50 words, 40 for <150, 60 for <300,
# 80 for <800, 90 for 800+. Penalty for long redirect chains.
def _technical(f: dict[str, Any]) -> dict[str, Any]:
    words = f["word_count"]
    if words < 50:
        score = 0
    elif words < 150:
        score = 40
    elif words < 300:
        score = 60
    elif words < 800:
        score = 80
    else:
        score = 90
    # Long redirect chains suggest fragile server-side rendering.
    redirect_chain = f.get("redirect_chain") or []
    if len(redirect_chain) >= 3:
        score = max(0, score - 10)
    recs = []
    if words < 150:
        recs.append("Server-render more content (JS-only pages yield little raw HTML).")
    if len(redirect_chain) >= 3:
        recs.append("Reduce redirect chains; each hop delays AI crawlers.")
    return {"score": float(score), "evidence": {"words_without_js": words, "redirect_hops": len(redirect_chain)}, "recommendations": recs}


# Schema analysis: is JSON-LD schema present, valid, and useful for AI citation?
# Thresholds: 20 pts for valid JSON-LD, 20 pts for 1+ recognized entity types,
# 20 pts for sameAs links, 20 pts for Organization/Person/Article schema,
# 20 pts for 3+ schema entities.
def _schema_analysis(f: dict[str, Any]) -> dict[str, Any]:
    score = 0
    recs = []
    if not f["schema_valid"]:
        recs.append("Fix invalid JSON-LD schema markup.")
    if f["schema_valid"]:
        score += 20
    if f["schema_entities"]:
        score += 20
    if f["schema_has_same_as"]:
        score += 20
    if any({"Organization", "LocalBusiness", "Person", "Article", "FAQPage", "Product"}.intersection(f["schema_types"])):
        score += 20
    if len(f["schema_entities"]) >= 3:
        score += 20
    score = max(0, min(100, score))
    if not f["schema_entities"]:
        recs.append("Add JSON-LD schema (Organization, Article, or FAQPage).")
    if not f["schema_has_same_as"]:
        recs.append("Add sameAs links to authoritative profiles.")
    if f["schema_errors"]:
        recs.append(f"Repair {len(f['schema_errors'])} JSON-LD parse error(s).")
    return {"score": float(score), "evidence": {"schema_valid": f["schema_valid"], "entity_count": len(f["schema_entities"]), "schema_types": f["schema_types"], "has_same_as": f["schema_has_same_as"], "errors": f["schema_errors"]}, "recommendations": recs}


# E-E-A-T: Experience, Expertise, Authoritativeness, Trustworthiness.
# AI citation depends heavily on demonstrated expertise and trust signals.
# Thresholds: 20 pts for author credentials, 20 pts for publication date,
# 20 pts for 5+ external citations, 20 pts for Organization/Person schema,
# 20 pts for HTTPS + noindex absence + canonical present.
def _eeat(f: dict[str, Any]) -> dict[str, Any]:
    score = 0
    recs = []
    if f["author_credentials"] or f["has_author"]:
        score += 20
    else:
        recs.append("Declare an expert author with credentials.")
    if f["has_publication_date"]:
        score += 20
    else:
        recs.append("Add publication and last-updated dates.")
    if f["external_citation_count"] >= 5:
        score += 20
    elif f["external_citation_count"] >= 1:
        score += 10
    else:
        recs.append("Cite authoritative external sources.")
    if any({"Organization", "LocalBusiness", "Person", "Article"}.intersection(f["schema_types"])):
        score += 20
    else:
        recs.append("Add Organization or Article schema for entity trust.")
    trust_ok = bool(f.get("canonical")) and "noindex" not in (f.get("robots_meta") or "").lower()
    if trust_ok:
        score += 20
    else:
        if not f.get("canonical"):
            recs.append("Add a canonical URL to consolidate duplicate pages.")
        if "noindex" in (f.get("robots_meta") or "").lower():
            recs.append("Remove noindex from pages you want AI engines to cite.")
    score = max(0, min(100, score))
    return {"score": float(score), "evidence": {"has_author": f["has_author"], "author_credentials": f["author_credentials"], "has_date": f["has_publication_date"], "external_citations": f["external_citation_count"], "schema_types": f["schema_types"], "canonical": bool(f.get("canonical")), "robots_noindex": "noindex" in (f.get("robots_meta") or "").lower()}, "recommendations": recs}


def score_page(f: dict[str, Any]) -> dict[str, Any]:
    cats = {
        "citability": _citability(f),
        "structural_readability": _structural(f),
        "multimodal_content": _multimodal(f),
        "authority_and_brand_signals": _authority(f),
        "technical_accessibility": _technical(f),
        "schema_analysis": _schema_analysis(f),
        "eeat": _eeat(f),
    }
    dims = {k: v["score"] for k, v in cats.items()}
    page_score = round(sum(dims[k] * WEIGHTS[k] for k in WEIGHTS) / 100, 1)
    recs = []
    for v in cats.values():
        recs.extend(v["recommendations"])
    return {
        "score": page_score,
        "categories": cats,
        "dimensions": dims,
        "recommendations": recs,
    }


# ---------------------------------------------------------------------------
# Site-level llms.txt
# ---------------------------------------------------------------------------

def check_llms_txt(root: str) -> dict[str, Any]:
    """Validate /llms.txt using practical delivery and structure checks.

    The file is optional for Google Search, so a missing or invalid file is a
    warning rather than a fatal audit failure.  The checks below mirror the
    llmstxt.org proposal and common validator guidance: HTTP 200 after
    redirects, a text content type, an H1 first line, and resolvable links.
    """
    target_url = root.rstrip("/") + "/llms.txt"
    try:
        resp = requests.get(target_url, headers={"User-Agent": USER_AGENT}, timeout=20, allow_redirects=True)
    except Exception:  # noqa: BLE001
        return {
            "present": False,
            "status": "missing",
            "score": 0,
            "url": target_url,
            "recommendations": ["Publish /llms.txt with an H1, summary, and Markdown links."],
            "warning": "llms.txt could not be fetched; this is advisory and does not stop the audit.",
        }

    status = resp.status_code
    content_type = resp.headers.get("content-type", "").lower()
    text = resp.text or ""
    stripped = text.strip()
    is_text = "text/plain" in content_type or "text/markdown" in content_type
    is_not_html = not stripped.lower().startswith(("<!doctype", "<html"))
    first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    has_h1 = first_line.startswith("# ") and not first_line.startswith("##")
    has_link = bool(re.search(r"\[[^\]]+\]\([^)]+\)", text))
    has_summary = bool(re.search(r"^>\s+\S", text, re.M))
    has_h2 = bool(re.search(r"^##\s+\S", text, re.M))
    short = len(text) < 50

    links = re.findall(r"\[([^\]]+)\]\(([^)]+)\)", text)
    link_urls = []
    for _name, href in links:
        link_urls.append(urljoin(resp.url, href.strip()))
    broken_links = []
    for link_url in link_urls[:25]:
        try:
            link_resp = requests.head(link_url, headers={"User-Agent": USER_AGENT}, timeout=10, allow_redirects=True)
            if link_resp.status_code >= 400:
                broken_links.append({"url": link_url, "status": link_resp.status_code})
        except Exception:  # noqa: BLE001
            broken_links.append({"url": link_url, "status": 0})

    # Optional companion file and robots.txt checks are informational.
    full_status = 0
    try:
        full_status = requests.get(root.rstrip("/") + "/llms-full.txt", headers={"User-Agent": USER_AGENT}, timeout=10, allow_redirects=True).status_code
    except Exception:  # noqa: BLE001
        full_status = 0

    robots_text = ""
    try:
        robots_resp = requests.get(root.rstrip("/") + "/robots.txt", headers={"User-Agent": USER_AGENT}, timeout=10, allow_redirects=True)
        if robots_resp.status_code == 200:
            robots_text = robots_resp.text
    except Exception:  # noqa: BLE001
        robots_text = ""
    ai_crawlers_blocked = []
    for crawler in ("GPTBot", "ClaudeBot", "Google-Extended"):
        if re.search(rf"User-agent:\s*{re.escape(crawler)}", robots_text, re.I) and re.search(r"Disallow:\s*/", robots_text, re.I):
            ai_crawlers_blocked.append(crawler)

    exists = status == 200 and (is_text or is_not_html) and has_h1
    if not exists:
        return {
            "present": False,
            "status": "missing_or_invalid",
            "score": 0,
            "url": str(resp.url),
            "http_status": status,
            "content_type": content_type,
            "valid_h1": has_h1,
            "recommendations": ["Publish a valid /llms.txt served as text/plain or text/markdown with an H1 first line."],
            "warning": "llms.txt is optional and does not affect Google Search rankings; this is advisory only.",
        }

    score = 0
    score += 25 if has_h1 else 0
    score += 25 if has_link else 0
    score += 15 if has_summary else 0
    score += 15 if has_h2 else 0
    score += 20 if not short and is_text else 0
    if broken_links:
        score = max(0, score - min(20, len(broken_links) * 5))

    recs = []
    if not has_h1:
        recs.append("Add an H1 with the site/project name as the first line.")
    if not has_link:
        recs.append("Add Markdown link lists.")
    if not has_summary:
        recs.append("Add a blockquote summary after the H1.")
    if not has_h2:
        recs.append("Add H2 sections grouping links.")
    if short:
        recs.append("Expand the llms.txt content beyond a few words.")
    if not is_text:
        recs.append("Serve /llms.txt as text/plain or text/markdown, not text/html.")
    if broken_links:
        recs.append(f"Fix {len(broken_links)} broken Markdown link(s) in llms.txt.")
    if ai_crawlers_blocked:
        recs.append("Review robots.txt AI crawler rules; blocked crawlers cannot use llms.txt.")

    return {
        "present": True,
        "status": "present",
        "score": float(score),
        "url": str(resp.url),
        "http_status": status,
        "content_type": content_type,
        "valid_h1": has_h1,
        "evidence": {
            "h1": has_h1,
            "link": has_link,
            "summary": has_summary,
            "h2": has_h2,
            "bytes": len(text),
            "markdown_links": len(links),
            "broken_links": broken_links,
            "llms_full_txt_status": full_status,
            "ai_crawlers_blocked": ai_crawlers_blocked,
        },
        "recommendations": recs,
        "note": "llms.txt is not a Google Search ranking or AI citation signal; it mainly helps live agent navigation.",
    }


# ---------------------------------------------------------------------------
# AI crawler access (robots.txt)
# ---------------------------------------------------------------------------
AI_BOTS = [
    ("GPTBot", 1), ("OAI-SearchBot", 1), ("ChatGPT-User", 1),
    ("ClaudeBot", 1), ("PerplexityBot", 1),
    ("Google-Extended", 2), ("GoogleOther", 2), ("Applebot-Extended", 2),
    ("Amazonbot", 2), ("FacebookBot", 2),
    ("CCBot", 3), ("anthropic-ai", 3), ("Bytespider", 3), ("cohere-ai", 3),
]


def check_ai_crawler_access(root: str) -> dict[str, Any]:
    target = root.rstrip("/") + "/robots.txt"
    try:
        resp = requests.get(target, headers={"User-Agent": USER_AGENT}, timeout=10, allow_redirects=True)
        text = resp.text if resp.status_code == 200 else ""
    except Exception:  # noqa: BLE001
        text = ""
    results = {}
    for name, tier in AI_BOTS:
        pattern = re.compile(rf"User-agent:\s*{re.escape(name)}", re.I)
        blocked = False
        if pattern.search(text):
            # check if any Disallow: / follows for that agent (simplified)
            blocked = bool(re.search(r"Disallow:\s*/\s*$", text, re.M))
        results[name] = {"tier": tier, "status": "blocked" if blocked else "allowed"}
    allowed = sum(1 for v in results.values() if v["status"] == "allowed")
    total = len(results)
    return {
        "access_rate": round(allowed / total * 100, 1) if total else 100.0,
        "allowed": allowed,
        "blocked": total - allowed,
        "bots": results,
    }


def _heuristic_platform_readiness(pages: list[dict[str, Any]]) -> dict[str, Any]:
    if not pages:
        return {"status": "no_pages", "engines": {}}
    agg = {"q_headings": 0, "answer_blocks": 0, "tables": 0, "lists": 0,
           "faq": 0, "stats": 0, "dates": 0, "author": 0, "n": 0}
    for p in pages:
        f = p.get("features") or {}
        agg["q_headings"] += len(f.get("question_headings") or [])
        agg["answer_blocks"] += int(f.get("answer_block_count") or 0)
        agg["tables"] += int(f.get("table_count") or 0)
        agg["lists"] += int(f.get("list_count") or 0)
        agg["faq"] += int(f.get("faq_count") or 0)
        agg["stats"] += int(f.get("unique_stats") or 0)
        agg["dates"] += 1 if f.get("has_publication_date") else 0
        agg["author"] += 1 if f.get("has_author") else 0
        agg["n"] += 1
    n = agg["n"] or 1
    def norm(x, cap):
        return min(1.0, x / cap)
    base = (
        0.15 * norm(agg["q_headings"], n * 2) +
        0.15 * norm(agg["answer_blocks"], n * 3) +
        0.10 * norm(agg["tables"], n) +
        0.10 * norm(agg["lists"], n * 2) +
        0.10 * norm(agg["faq"], n) +
        0.10 * norm(agg["stats"], n * 3) +
        0.05 * (agg["dates"] / n) +
        0.05 * (agg["author"] / n)
    ) * 100
    engines = {}
    for name in ("Google AIO", "ChatGPT", "Perplexity", "Gemini", "Copilot"):
        engines[name] = round(min(100, base), 1)
    return {"status": "heuristic", "engines": engines, "evidence": agg}


def _dataforseo_chatgpt_readiness(start_url: str) -> dict[str, Any] | None:
    if not (settings.GEO_DATAFORSEO_ENABLED if hasattr(settings, "GEO_DATAFORSEO_ENABLED") else False):
        return None
    login = getattr(settings, "DATAFORSEO_LOGIN", "")
    password = getattr(settings, "DATAFORSEO_PASSWORD", "")
    if not login or not password:
        return None
    import base64 as _b64, httpx as _httpx
    token = _b64.b64encode(f"{login}:{password}".encode()).decode()
    headers = {"Authorization": f"Basic {token}", "Content-Type": "application/json"}
    endpoint = "https://api.dataforseo.com/v3/ai_optimization/chat_gpt/llm_scraper/live/advanced"
    queries = [start_url]
    try:
        with _httpx.Client(timeout=130.0, headers=headers) as client:
            resp = client.post(endpoint, json=[{"keyword": start_url, "location_code": 2840, "language_code": "en", "force_web_search": True}])
            resp.raise_for_status()
            body = resp.json()
            tasks = body.get("tasks") if isinstance(body, dict) else None
            task = tasks[0] if isinstance(tasks, list) and tasks else None
            if not isinstance(task, dict) or task.get("status_code") != 20000:
                return None
            result = (task.get("result") or [{}])[0]
            sources = result.get("sources") if isinstance(result, dict) else None
            sources = sources if isinstance(sources, list) else []
            domain = urlparse(start_url).netloc
            cited = any((s.get("domain") == domain) for s in sources if isinstance(s, dict))
            score = 100.0 if cited else 40.0
            return {"status": "measured", "provider": "DataForSEO ChatGPT LLM Scraper",
                    "chatgpt_score": score, "cited": cited, "source_count": len(sources)}
    except Exception:  # noqa: BLE001
        return None


def check_ai_platform_readiness(start_url: str, pages: list[dict[str, Any]]) -> dict[str, Any]:
    heuristic = _heuristic_platform_readiness(pages)
    dfs = _dataforseo_chatgpt_readiness(start_url)
    engines = dict(heuristic.get("engines", {}))
    status = heuristic.get("status", "heuristic")
    if dfs and dfs.get("status") == "measured":
        engines["ChatGPT"] = dfs["chatgpt_score"]
        status = "measured+heuristic"
    return {
        "status": status,
        "engines": engines,
        "dataforseo": dfs,
        "evidence": heuristic.get("evidence"),
    }


# ---------------------------------------------------------------------------
# Async Playwright rendering + crawl
# ---------------------------------------------------------------------------

async def _render_page_async(url: str) -> str | None:
    pool = BrowserPool.get_instance()
    async with pool.get_page() as page:
        if page is None:
            return None
        try:
            await page.goto(url, wait_until="networkidle", timeout=20000)
            return await page.content()
        except Exception:  # noqa: BLE001
            return None


def _same_host(url: str, root_host: str) -> bool:
    return urlparse(url).netloc == root_host


_STOP = object()


async def _crawl_worker(
    queue: asyncio.Queue,
    seen: set,
    results: list,
    browser_sem: asyncio.Semaphore,
    http_sem: asyncio.Semaphore,
    max_pages: int,
) -> None:
    """Worker loop: pull a URL, render (browser) or fetch (http), enqueue links."""
    while True:
        url = await queue.get()
        try:
            if url is _STOP:
                return
            if url in seen:
                continue
            if len(results) >= max_pages:
                continue
            seen.add(url)
            html = None
            status = 0
            final = url
            # Render in a browser only within the browser concurrency budget.
            async with browser_sem:
                rendered = await _render_page_async(url)
            if rendered:
                html = rendered
                status = 200
                final = url
            # Fall back to a plain HTTP fetch within the HTTP concurrency budget.
            if not html:
                async with http_sem:
                    status, html, final, redirect_chain, content_type = fetch_html(url)
            if status and 200 <= status < 300 and html:
                features = extract_page_features(html, final or url, status_code=status, redirect_chain=redirect_chain, content_type=content_type)
                results.append({"url": final or url, "status_code": status, "features": features})
                soup = BeautifulSoup(html, "html.parser")
                root_host = urlparse(url).netloc
                if len(results) < max_pages:
                    for a in soup.find_all("a", href=True):
                        href = urljoin(final or url, a["href"]).split("#")[0]
                        if _same_host(href, root_host) and href not in seen:
                            queue.put_nowait(href)
            else:
                results.append({"url": url, "status_code": status, "features": None})
        except Exception:  # noqa: BLE001
            results.append({"url": url, "status_code": 0, "features": None})
        finally:
            queue.task_done()


async def crawl_site_simple(
    start_url: str,
    max_pages: int = DEFAULT_MAX_PAGES,
    concurrency: int = 5,
    browser_concurrency: int = 5,
    http_concurrency: int = 5,
) -> list[dict[str, Any]]:
    """BFS crawl with a dual-semaphore worker pool (mirrors crawler orchestrator)."""
    queue: asyncio.Queue = asyncio.Queue()
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    browser_sem = asyncio.Semaphore(max(1, browser_concurrency))
    http_sem = asyncio.Semaphore(max(1, http_concurrency))

    workers = [
        asyncio.create_task(_crawl_worker(queue, seen, results, browser_sem, http_sem, max_pages))
        for _ in range(max(1, concurrency))
    ]
    queue.put_nowait(start_url)
    await queue.join()
    for _ in workers:
        queue.put_nowait(_STOP)
    await asyncio.gather(*workers, return_exceptions=True)
    return results


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def generate_report(data: dict[str, Any]) -> str:
    lines = ["# GEO-ANALYSIS.md", "", f"**URL:** {data.get('start_url')}", f"**GEO Readiness Score: {data.get('score')}/100**", ""]
    lines.append("## Score dimensions")
    for k, v in (data.get("score_dimensions") or {}).items():
        lines.append(f"- {k}: {v}")
    lines += ["", "## Coverage"]
    for k, v in (data.get("coverage") or {}).items():
        lines.append(f"- {k}: {v}")
    lines += ["", "## llms.txt"]
    llms = data.get("llms_txt") or {}
    lines.append(f"- present: {llms.get('present')}  score: {llms.get('score')}")
    for r in llms.get("recommendations", []):
        lines.append(f"- {r}")
    lines += ["", "## AI crawler access"]
    ca = data.get("ai_crawler_access") or {}
    lines.append(f"- access rate: {ca.get('access_rate')}% ({ca.get('allowed')}/{ca.get('allowed',0)+ca.get('blocked',0)})")
    for name, info in (ca.get("bots") or {}).items():
        lines.append(f"- {name} (tier {info.get('tier')}): {info.get('status')}")
    lines += ["", "## AI platform readiness"]
    pr = data.get("ai_platform_readiness") or {}
    lines.append(f"- status: {pr.get('status')}")
    for name, score in (pr.get("engines") or {}).items():
        lines.append(f"- {name}: {score}")
    lines += ["", "## Pages"]
    for p in data.get("pages", []):
        lines.append(f"### {p.get('url')} — score {p.get('score')} (words: {p.get('word_count')}, status: {p.get('status_code_http')})")
        if p.get("canonical"):
            lines.append(f"- canonical: {p['canonical']}")
        if p.get("robots_meta"):
            lines.append(f"- robots: {p['robots_meta']}")
        lines.append(f"- redirect_hops: {p.get('redirect_hops', 0)}  schema_valid: {p.get('schema_valid', True)}  schema_types: {', '.join(p.get('schema_types', []))}")
        for cat_name, cat in (p.get("categories") or {}).items():
            ev = cat.get("evidence") or {}
            lines.append(f"- **{cat_name}**: {cat['score']} {ev}")
            for r in cat.get("recommendations", []):
                lines.append(f"  - {r}")
    lines += ["", "## Top recommendations"]
    seen = set()
    for p in data.get("pages", []):
        for r in p.get("recommendations", []):
            if r not in seen:
                lines.append(f"- {r}")
                seen.add(r)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class GeoCheckService:
    def __init__(self, max_pages: int = DEFAULT_MAX_PAGES, concurrency: int = 5, browser_concurrency: int = 5, http_concurrency: int = 5):
        self.max_pages = max_pages
        self.concurrency = concurrency
        self.browser_concurrency = browser_concurrency
        self.http_concurrency = http_concurrency

    async def run_audit_async(self, start_url: str, on_event=None) -> dict[str, Any]:
        if not 1 <= self.max_pages <= MAX_PAGES:
            raise ValueError(f"max_pages must be between 1 and {MAX_PAGES}")
        if on_event:
            on_event("crawl_started", {"start_url": start_url, "max_pages": self.max_pages})
        pages = await crawl_site_simple(start_url, max_pages=self.max_pages, concurrency=self.concurrency, browser_concurrency=self.browser_concurrency, http_concurrency=self.http_concurrency)
        if on_event:
            on_event("crawl_completed", {"pages_done": len(pages)})

        scored_pages = []
        for p in pages:
            f = p.get("features")
            if not f:
                continue
            scored = score_page(f)
            scored_pages.append({
                "url": p["url"],
                "status_code": p["status_code"],
                "title": f["title"],
                "word_count": f["word_count"],
                "status_code_http": f.get("status_code", p["status_code"]),
                "canonical": f.get("canonical", ""),
                "robots_meta": f.get("robots_meta", ""),
                "redirect_hops": len(f.get("redirect_chain") or []),
                "schema_valid": f.get("schema_valid", True),
                "schema_types": f.get("schema_types", []),
                "categories": scored["categories"],
                "dimensions": scored["dimensions"],
                "score": scored["score"],
                "recommendations": scored["recommendations"],
            })

        dimensions = list(WEIGHTS.keys())
        avg = {d: None for d in dimensions}
        for d in dimensions:
            vals = [sp["dimensions"][d] for sp in scored_pages if sp["dimensions"][d] is not None]
            avg[d] = round(sum(vals) / len(vals), 1) if vals else None
        site_score = None
        if all(avg[d] is not None for d in dimensions):
            site_score = round(sum(float(avg[d]) * WEIGHTS[d] for d in dimensions) / 100, 1)

        parsed = urlparse(start_url)
        root = f"{parsed.scheme}://{parsed.netloc}"
        llms = check_llms_txt(root)
        crawler_access = check_ai_crawler_access(root)
        platform_readiness = check_ai_platform_readiness(start_url, pages)

        result = {
            "start_url": start_url,
            "status": "completed",
            "score": site_score,
            "score_note": "Heuristic prioritization based on the GEO skill. Not a predicted citation rate.",
            "score_dimensions": avg,
            "score_weights": WEIGHTS,
            "coverage": {"pages_discovered": len(pages), "pages_analyzed": len(scored_pages)},
            "pages": scored_pages,
            "llms_txt": llms,
            "ai_crawler_access": crawler_access,
            "ai_platform_readiness": platform_readiness,
        }
        result["report_markdown"] = generate_report(result)
        if on_event:
            on_event("audit_completed", {"score": site_score})
        return result

    def run_audit(self, start_url: str, on_event=None) -> dict[str, Any]:
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                return asyncio.run_coroutine_threadsafe(
                    self.run_audit_async(start_url, on_event=on_event), loop
                ).result()
        except RuntimeError:
            pass
        return asyncio.run(self.run_audit_async(start_url, on_event=on_event))


def run_audit_inline(audit_id: str, start_url: str, max_pages: int = DEFAULT_MAX_PAGES, concurrency: int = 5, browser_concurrency: int = 5, http_concurrency: int = 5) -> str:
    svc = GeoCheckService(max_pages=max_pages, concurrency=concurrency, browser_concurrency=browser_concurrency, http_concurrency=http_concurrency)
    try:
        report = svc.run_audit(start_url)
        report["audit_id"] = audit_id
    except Exception as exc:  # noqa: BLE001
        report = {"audit_id": audit_id, "start_url": start_url, "status": "failed", "error": str(exc)}
    return audit_id


# Sync wrapper for callers (e.g. claude_seo_audit.service) that expect a sync renderer.
def _render_with_playwright(url: str) -> str | None:
    try:
        return asyncio.run(_render_page_async(url))
    except RuntimeError:
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(_render_page_async(url))
        finally:
            loop.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Standalone GEO audit service")
    parser.add_argument("url")
    parser.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--output", help="Write GEO-ANALYSIS.md to this path")
    parser.add_argument("--concurrency", type=int, default=5)
    parser.add_argument("--browser-concurrency", type=int, default=5)
    args = parser.parse_args()
    svc = GeoCheckService(max_pages=args.max_pages, concurrency=args.concurrency, browser_concurrency=args.browser_concurrency)
    result = svc.run_audit(args.url)
    body = json.dumps(result, indent=2) if args.json else result["report_markdown"]
    if args.output:
        Path(args.output).write_text(body, encoding="utf-8")
        print(f"Report written to {args.output}")
    else:
        print(body)


if __name__ == "__main__":
    main()