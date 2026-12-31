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
import copy
import hashlib
import json
import re
import sys
import time
import urllib.robotparser
from pathlib import Path
from app.modules.crawler.rendering.browser_pool import BrowserPool
from typing import Any, Callable, Optional
from urllib.parse import urljoin, urlparse

import requests
from app.core.config import settings
from app.core.logger import logger
from bs4 import BeautifulSoup

# Make the project package importable when run as a script.
_BACKEND = Path(__file__).resolve().parents[4]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

try:
    import crawl_site as vendor_crawl_site  # noqa: E402
except ImportError:
    from . import vendor_fallback as vendor_crawl_site

DEFAULT_MAX_PAGES = 100
MAX_PAGES = 500
USER_AGENT = "Mozilla/5.0 (compatible; GeoAuditBot/1.0)"
WIKIPEDIA_USER_AGENT = "MyAuditTool/1.0 (https://example.com; contact@example.com)"
WEIGHTS = {
    "citability": 20,
    "structural_readability": 15,
    "multimodal_content": 10,
    "authority_and_brand_signals": 15,
    "technical_accessibility": 15,
    "schema_analysis": 15,
    "eeat": 10,
}

# Content scoring weight (additive; not part of WEIGHTS).  content_depth is only
# included in a page's score when Phase 2 content-extraction data is present,
# otherwise the score is computed over the 7 WEIGHTS dimensions unchanged.
CONTENT_WEIGHT = 15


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


def fetch_html(url: str, timeout: int = 10) -> tuple[int, str, str, list[str], str]:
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


def _is_2xx_html(status: int, content_type: str) -> bool:
    """True when status is 2xx and content type is HTML (or missing/ambiguous).

    A missing content type is treated as HTML so fetchers that omit the header
    are not incorrectly classified as non-HTML; the ambiguity is recorded in
    the raw/rendered metadata.
    """
    if not (200 <= status < 300):
        return False
    ct = (content_type or "").strip().lower()
    if ct == "":
        return True
    return "text/html" in ct


def _word_count(html: str) -> int:
    """Visible-text word count for an HTML string (same token rule as features)."""
    return len(re.findall(r"\b[\w'-]+\b", _visible_text(html or "")))


def _robots_parser(root: str) -> urllib.robotparser.RobotFileParser:
    """Fetch and parse /robots.txt for the site root.

    Not a complete RFC 9309 implementation; covers common robots.txt rules
    (per-agent groups and User-agent: *). Non-standard extensions may not be
    supported. The site-root result is authoritative for AI-crawler access.
    """
    target = root.rstrip("/") + "/robots.txt"
    parser = urllib.robotparser.RobotFileParser()
    try:
        resp = requests.get(target, headers={"User-Agent": USER_AGENT}, timeout=10, allow_redirects=True)
        if resp.status_code == 200:
            parser.parse(resp.text.splitlines())
        else:
            parser.parse([])
    except Exception:  # noqa: BLE001
        parser.parse([])
    return parser


def _is_crawler_blocked(parser: urllib.robotparser.RobotFileParser, user_agent: str, path: str = "/") -> bool:
    """Check per-agent and User-agent: * rules via urllib.robotparser."""
    return not parser.can_fetch(user_agent, path)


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


# Content extraction (Phase 2): main-content/boilerplate separation and
# answerable content blocks. These are additive fields; existing word_count /
# paragraph_count remain full-document and scoring does not consume them yet.

# Common boilerplate selectors removed when no <main>/<article> exists. Forms
# are intentionally kept (login/contact forms are often the main content).
_BOILERPLATE_SELECTORS = [
    "nav",
    "footer",
    "aside",
    "[role='navigation']",
    "[role='complementary']",
    "[role='banner']",
    "[role='contentinfo']",
    "[class*='cookie']",
    "[class*='consent']",
    "[class*='navigation']",
    "[class*='navbar']",
    "[class*='sidebar']",
    "[class*='breadcrumb']",
    "[class*='advertis']",
    "[class*='promo']",
    "[class*='popup']",
    "[class*='modal']",
]

# Page-role classification rules (checked in order). Auth pages are excluded from site scoring.
_PAGE_ROLE_RULES = [
    ("auth", r"sign-?in|log-?in|register"),
    ("policy", r"privacy|terms|refund"),
    ("location_service", r"-in-[a-z-]+/?$"),
]


def _classify_page_role(url: str) -> str:
    """Classify a page's role by URL pattern. Returns one of: auth, policy, location_service, other."""
    path = urlparse(url).path.lower()
    for role, pattern in _PAGE_ROLE_RULES:
        if re.search(pattern, path):
            return role
    return "other"

_ANSWERABLE_RE = re.compile(r"\b\d+(?:[.,]\d+)?%?\b|\b(is|are|was|were|means|refers to)\b", re.IGNORECASE)
_QUESTION_RE = re.compile(r"^(what|how|why|when|where|who|which|can|does|do|is|are|should|will)\b", re.IGNORECASE)

def _extract_main_content(soup: Any, full_word_count: int) -> tuple[Any, str, int]:
    """Return (main_element, method, removed_element_count).

    Prefers <main>/<article>; otherwise removes common boilerplate selectors and
    detects repeated DOM subtrees (by content hash) for sites without footer
    tags. Keeps the result only if it retains a substantial share of the text.
    Falls back to the full document.
    """
    main_el = soup.find("main")
    if main_el is None:
        main_el = soup.find("article")
    if main_el is not None:
        method = "main_element" if main_el.name == "main" else "article_element"
        return main_el, method, 0
    filtered = copy.deepcopy(soup)
    removed = 0
    for selector in _BOILERPLATE_SELECTORS:
        for el in filtered.select(selector):
            removed += 1
            el.decompose()
    # Detect repeated DOM subtrees by content hash (for sites without footer/nav tags).
    # Subtrees whose text hash appears more than once are removed (keep first occurrence).
    seen_hashes: set[str] = set()
    for tag in filtered.find_all(["div", "section", "header", "aside", "span"]):
        text = " ".join(tag.stripped_strings)
        if len(text) < 20:
            continue
        h = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if h in seen_hashes:
            tag.decompose()
            removed += 1
        else:
            seen_hashes.add(h)
    filtered_words = len(re.findall(r"\b[\w'-]+\b", _visible_text(str(filtered))))
    if removed > 0 and filtered_words >= 0.2 * max(full_word_count, 1):
        return filtered, "boilerplate_filtered", removed
    return soup, "full_document", 0


def _extract_answerable_blocks(soup: Any) -> tuple[int, int, list[str]]:
    """Count answerable blocks and Q&A pairs; return capped text samples.

    Answerable blocks: paragraphs of 40-170 words containing a statistic or a
    definition/identity verb, plus <details> blocks. Q&A pairs: a question-like
    heading followed by a non-heading answer sibling, plus <details> items.
    """
    samples: list[str] = []

    def _add_sample(text: str) -> None:
        if len(samples) < 5 and text and text not in samples:
            samples.append(text[:300])

    answerable = 0
    for p in soup.find_all("p"):
        text = " ".join(p.stripped_strings)
        wc = len(re.findall(r"\b[\w'-]+\b", text))
        if 40 <= wc <= 170 and _ANSWERABLE_RE.search(text):
            answerable += 1
            _add_sample(text)
    for d in soup.find_all("details"):
        answerable += 1
        _add_sample(d.get_text(" ", strip=True))

    qa_pairs = 0
    for _d in soup.find_all("details"):
        qa_pairs += 1
    for h in soup.find_all(re.compile(r"^h[2-4]$")):
        text = h.get_text(" ", strip=True)
        if not (text.endswith("?") or _QUESTION_RE.match(text)):
            continue
        nxt = h.find_next_sibling()
        while nxt is not None and nxt.name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            nxt = nxt.find_next_sibling()
        if nxt is not None and nxt.get_text(strip=True):
            qa_pairs += 1
            _add_sample(nxt.get_text(" ", strip=True))
    return answerable, qa_pairs, samples


# Content-depth scoring (Phase 3).  Only meaningful when Phase 2 content
# extraction produced data (main_content_word_count / content_extraction_method
# are present).  Otherwise returns None so callers preserve the existing 7-dim
# score unchanged.
def _content_depth(f: dict[str, Any]) -> float | None:
    if f.get("content_extraction_method") is None and f.get("main_content_word_count") is None:
        return None
    score = 0
    main_wc = f.get("main_content_word_count") or 0
    if main_wc >= 800:
        score += 30
    elif main_wc >= 300:
        score += 20
    elif main_wc >= 100:
        score += 10
    answerable = int(f.get("answerable_block_count") or 0)
    if not _evidence_ok(f, "answerable_block_samples"):
        answerable = 0
    if answerable >= 3:
        score += 25
    elif answerable >= 1:
        score += 15
    qa = f.get("qa_pair_count") or 0
    if qa >= 3:
        score += 20
    elif qa >= 1:
        score += 10
    boilerplate_ratio = f.get("boilerplate_ratio") or 0.0
    if boilerplate_ratio <= 0.2:
        score += 15
    elif boilerplate_ratio <= 0.5:
        score += 8
    return max(0, min(100, score))


def _content_depth_evidence(f: dict[str, Any]) -> dict[str, Any]:
    return {
        "content_extraction_method": f.get("content_extraction_method"),
        "main_content_word_count": f.get("main_content_word_count"),
        "boilerplate_ratio": f.get("boilerplate_ratio"),
        "answerable_block_count": f.get("answerable_block_count"),
        "qa_pair_count": f.get("qa_pair_count"),
    }


# Page-type classification (Phase 3).  Additive metadata only; never alters any
# category weight or core score by itself.
def _classify_page(f: dict[str, Any]) -> dict[str, Any]:
    schema_types = set(f.get("schema_types") or [])
    faq_count = int(f.get("faq_count") or 0)
    qa_pairs = int(f.get("qa_pair_count") or 0)
    question_headings = f.get("question_headings") or []
    has_product = "Product" in schema_types
    has_article = bool({"Article", "BlogPosting", "NewsArticle"}.intersection(schema_types))
    has_faq = "FAQPage" in schema_types
    has_local = bool({"LocalBusiness", "Organization"}.intersection(schema_types))
    word_count = int(f.get("word_count") or 0)
    canonical = bool(f.get("canonical"))
    has_date = bool(f.get("has_publication_date"))
    has_author = bool(f.get("has_author"))

    signals = {
        "product": 3 if has_product else 0,
        "faq": (2 if has_faq else 0) + (1 if faq_count >= 3 else 0) + (1 if qa_pairs >= 3 else 0),
        "article": (2 if has_article else 0) + (1 if (has_date and has_author and word_count >= 500) else 0),
        "local_business": 2 if has_local else 0,
        "landing": 1 if (canonical and not has_article and word_count < 300) else 0,
    }
    best = max(signals.items(), key=lambda kv: kv[1])
    page_type = best[0] if best[1] > 0 else "generic"
    confidence = min(0.95, 0.4 + 0.1 * signals.get(page_type, 0))
    evidence = {
        "schema_types": sorted(schema_types),
        "faq_count": faq_count,
        "qa_pair_count": qa_pairs,
        "question_heading_count": len(question_headings),
        "has_product": has_product,
        "has_article": has_article,
        "has_local_business": has_local,
        "has_publication_date": has_date,
        "has_author": has_author,
        "word_count": word_count,
        "canonical": canonical,
    }
    return {"page_type": page_type, "confidence": round(confidence, 2), "evidence": evidence}


# Content duplicate detection (Phase 4).  Additive only; never alters category
# weights or core scores.
NEAR_DUPLICATE_THRESHOLD = 0.85


def _normalized_tokens(text: str) -> list[str]:
    return [w for w in re.findall(r"\b[\w'-]+\b", (text or "").lower()) if len(w) > 2]


def _normalized_words(text: str) -> set[str]:
    return set(_normalized_tokens(text))


def _content_fingerprint(visible_text: str) -> str:
    """Stable sha256 fingerprint of normalized visible text for exact-dup detection.

    Tokens are joined in document order (not a set) so the digest is stable
    across processes and preserves word order.  The input must be the full
    visible text; truncating it (e.g. to a preview) creates false duplicates
    when pages share a long header/hero block.
    """
    return hashlib.sha256(" ".join(_normalized_tokens(visible_text)).encode("utf-8")).hexdigest()


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _detect_content_duplicates(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group scored pages into exact + near-duplicate groups.

    Returns a list of group dicts: {group_id, representative_url, member_urls,
    size, similarity}.  Pages are mutated in place with:
      content_hash, is_duplicate, duplicate_of, duplicate_group_id.
    A page belongs to at most one group (first match wins).  Representative is
    the canonical page when one exists, else the first member by URL order.
    """
    scored = [p for p in pages if p.get("features")]
    for p in scored:
        f = p["features"]
        # Use the full normalized text, not the 1800-char preview: pages that
        # share a long header/hero block would otherwise be false duplicates.
        visible = f.get("visible_text") or f.get("excerpt") or ""
        p["content_hash"] = _content_fingerprint(visible) if visible else None
        p["is_duplicate"] = False
        p["duplicate_of"] = None
        p["duplicate_group_id"] = None
        p["_word_set"] = _normalized_words(visible)

    groups: list[dict[str, Any]] = []
    used: set[int] = set()
    group_counter = 0

    def _new_group(representative: dict[str, Any], members: list[dict[str, Any]], similarity: float) -> dict[str, Any]:
        nonlocal group_counter
        group_counter += 1
        gid = f"dup_{group_counter}"
        for m in members:
            m["duplicate_group_id"] = gid
            m["is_duplicate"] = m is not representative
            m["duplicate_of"] = None if m is representative else representative["url"]
        return {
            "group_id": gid,
            "representative_url": representative["url"],
            "member_urls": [m["url"] for m in members],
            "size": len(members),
            "similarity": round(similarity, 3),
        }

    # Exact duplicates: same content hash (non-empty).
    by_hash: dict[str, list[dict[str, Any]]] = {}
    for p in scored:
        h = p.get("content_hash")
        if h:
            by_hash.setdefault(h, []).append(p)
    for h, members in by_hash.items():
        if len(members) < 2:
            continue
        members.sort(key=lambda p: (not bool(p["features"].get("canonical")), p["url"]))
        rep = members[0]
        for m in members:
            used.add(id(m))
        groups.append(_new_group(rep, members, 1.0))

    # Near-duplicates: pairwise Jaccard among unused pages with content.
    remaining = [p for p in scored if id(p) not in used and p.get("content_hash")]
    for i in range(len(remaining)):
        if id(remaining[i]) in used:
            continue
        cluster = [remaining[i]]
        used.add(id(remaining[i]))
        for j in range(i + 1, len(remaining)):
            if id(remaining[j]) in used:
                continue
            if _jaccard(remaining[i]["_word_set"], remaining[j]["_word_set"]) >= NEAR_DUPLICATE_THRESHOLD:
                cluster.append(remaining[j])
                used.add(id(remaining[j]))
        if len(cluster) >= 2:
            cluster.sort(key=lambda p: (not bool(p["features"].get("canonical")), p["url"]))
            rep = cluster[0]
            sim = min(_jaccard(rep["_word_set"], m["_word_set"]) for m in cluster[1:])
            groups.append(_new_group(rep, cluster, sim))

    # Clean up internal helper field.
    for p in scored:
        p.pop("_word_set", None)
    return groups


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

    # self-contained answer blocks: paragraphs of 40-170 words with a stat or definition.
    # Each heuristic signal also keeps concrete samples; scoring credits a signal
    # only when at least one sample is recorded (evidence-gated scoring).
    answer_block_pattern = re.compile(r"\b\d+(?:[.,]\d+)?%?\b|\b(is|are|means|refers to)\b")
    answer_blocks = 0
    answer_block_samples: list[str] = []
    for c, p in zip(paragraph_word_counts, paragraphs):
        if 40 <= c <= 170 and answer_block_pattern.search(p):
            answer_blocks += 1
            if len(answer_block_samples) < 5:
                answer_block_samples.append(p[:300])
    # direct answer in first 60 words
    first_60 = " ".join(visible_text.split()[:60])
    direct_answer = bool(re.match(r"^(this|the|it|yes|no|[a-z]+ (is|are|was|were) )", first_60, re.I))
    direct_answer_excerpt = first_60[:200]
    # attributed claims: explicit source attribution, not just keyword presence
    attributed_pattern = re.compile(
        r"according to [A-Z][a-zA-Z]+|per (?:a |the )?(?:study|report|research|survey)|"
        r"\([A-Za-z][^)]*,\s*\d{4}\)|as (?:reported|noted|stated) by",
    )
    attributed_matches = attributed_pattern.findall(visible_text)
    attributed = bool(attributed_matches)
    attributed_claim_samples = [m[:200] for m in attributed_matches[:3]]
    # definitions: "X is/are ..."
    definition_pattern = re.compile(r"\b\w[\w-]* (?:is|are|means|refers to) ")
    definition_matches = definition_pattern.findall(visible_text)
    definitions = len(definition_matches)
    definition_samples = [m[:120] for m in definition_matches[:3]]
    # unique numeric facts
    stat_values = re.findall(r"\b\d+(?:[.,]\d+)?%?", visible_text)
    unique_stats = len(set(stat_values))
    unique_stat_samples = list(dict.fromkeys(stat_values))[:5]
    external_citation_samples = [str(link)[:300] for link in external_links[:5]]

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

    # Content extraction (Phase 2): additive main-content/boilerplate + answerable blocks.
    # word_count/paragraph_count remain full-document; new fields are separate.
    word_count = len(re.findall(r"\b[\w'-]+\b", visible_text))
    paragraph_count = len(paragraphs)
    main_el, content_method, removed_elements = _extract_main_content(soup, word_count)
    main_text = _visible_text(str(main_el))
    main_word_count = len(re.findall(r"\b[\w'-]+\b", main_text))
    main_paragraph_count = len([" ".join(p.stripped_strings) for p in main_el.find_all("p") if " ".join(p.stripped_strings)])
    boilerplate_word_count = max(0, word_count - main_word_count)
    boilerplate_ratio = round(boilerplate_word_count / word_count, 4) if word_count else 0.0
    answerable_block_count, qa_pair_count, answerable_samples = _extract_answerable_blocks(main_el)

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
        "word_count": word_count,
        "paragraph_count": paragraph_count,
        "answer_block_count": answer_blocks,
        "answer_block_samples": answer_block_samples,
        "direct_answer_in_first_60": direct_answer,
        "direct_answer_excerpt": direct_answer_excerpt,
        "attributed_claims": attributed,
        "attributed_claim_samples": attributed_claim_samples,
        "definitions": definitions,
        "definition_samples": definition_samples,
        "unique_stats": unique_stats,
        "unique_stat_samples": unique_stat_samples,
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
        "external_citation_samples": external_citation_samples,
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
        "visible_text": visible_text,
        "excerpt": visible_text[:1800],
        # Phase 2 content extraction (additive; scoring does not consume these yet).
        "main_content_word_count": main_word_count,
        "main_content_paragraph_count": main_paragraph_count,
        "boilerplate_word_count": boilerplate_word_count,
        "boilerplate_ratio": boilerplate_ratio,
        "boilerplate_removed_elements": removed_elements,
        "content_extraction_method": content_method,
        "answerable_block_count": answerable_block_count,
        "qa_pair_count": qa_pair_count,
        "answerable_block_samples": answerable_samples,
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
def _evidence_ok(f: dict[str, Any], sample_key: str) -> bool:
    """Evidence gate for heuristic signals.

    Feature dicts from extract_page_features carry a sample list per heuristic
    signal. A signal earns points only when that list has at least one concrete
    sample (the matched sentence, stat, or URL). Legacy feature dicts that do
    not carry the sample key keep the previous behaviour.
    """
    if sample_key not in f:
        return True
    return bool(f.get(sample_key))


def _gate_int(f: dict[str, Any], value: int, sample_key: str, name: str, gated: list[str]) -> int:
    if not _evidence_ok(f, sample_key):
        if value:
            gated.append(name)
        return 0
    return value


def _gate_bool(f: dict[str, Any], value: bool, sample_key: str, name: str, gated: list[str]) -> bool:
    if not _evidence_ok(f, sample_key):
        if value:
            gated.append(name)
        return False
    return value


def _citability(f: dict[str, Any]) -> dict[str, Any]:
    gated: list[str] = []
    answer_blocks = _gate_int(f, int(f["answer_block_count"]), "answer_block_samples", "answer_blocks", gated)
    direct_answer = _gate_bool(f, bool(f["direct_answer_in_first_60"]), "direct_answer_excerpt", "direct_answer", gated)
    attributed = _gate_bool(f, bool(f["attributed_claims"]), "attributed_claim_samples", "attributed_claims", gated)
    definitions = _gate_int(f, int(f["definitions"]), "definition_samples", "definitions", gated)
    unique_stats = _gate_int(f, int(f["unique_stats"]), "unique_stat_samples", "unique_stats", gated)

    score = 0
    if answer_blocks >= 1:
        score += 20
    if answer_blocks >= 3:
        score += 15
    if direct_answer:
        score += 15
    if attributed:
        score += 15
    if definitions >= 2:
        score += 10
    if unique_stats >= 3:
        score += 10
    if f["word_count"] >= 500:
        score += 10
    if f["word_count"] >= 1000:
        score += 5
    score = max(0, min(100, score))
    recs = []
    if answer_blocks == 0:
        recs.append("Add concise, self-contained answer passages (40-170 words).")
    if not direct_answer:
        recs.append("Put the direct answer in the first 60 words.")
    if not attributed:
        recs.append("Attribute specific claims to sources.")
    if definitions < 2:
        recs.append("Use 'X is/are ...' definitions.")
    if unique_stats < 3:
        recs.append("Include unique, sourced data points.")
    samples = {
        "answer_blocks": list(f.get("answer_block_samples") or [])[:2],
        "direct_answer": (f.get("direct_answer_excerpt") or "")[:160] if direct_answer else "",
        "attributed_claims": list(f.get("attributed_claim_samples") or [])[:2],
        "definitions": list(f.get("definition_samples") or [])[:2],
        "stats": list(f.get("unique_stat_samples") or [])[:3],
    }
    return {
        "score": float(score),
        "evidence": {
            "answer_blocks": answer_blocks,
            "direct_answer": direct_answer,
            "attributed": attributed,
            "definitions": definitions,
            "stats": unique_stats,
            "samples": samples,
        },
        "recommendations": recs,
        "gated_signals": gated,
    }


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
    gated: list[str] = []
    citations = _gate_int(f, int(f["external_citation_count"]), "external_citation_samples", "external_citations", gated)
    score = 0
    if f["has_author"]:
        score += 20
    if f["has_publication_date"]:
        score += 15
    score += min(citations, 4) * 8
    if any({"Organization", "LocalBusiness", "Person", "Article", "FAQPage"}.intersection(f["schema_types"])):
        score += 15
    if f["schema_has_same_as"]:
        score += 15
    if citations >= 5:
        score += 10
    score = max(0, min(100, score))
    recs = []
    if not f["has_author"]:
        recs.append("Identify the author/expert with credentials.")
    if not f["has_publication_date"]:
        recs.append("Add publication/last-updated dates.")
    if citations == 0:
        recs.append("Cite primary/external sources.")
    if not f["schema_has_same_as"]:
        recs.append("Add sameAs/entity schema.")
    return {
        "score": float(score),
        "evidence": {
            "has_author": f["has_author"],
            "has_date": f["has_publication_date"],
            "external_citations": citations,
            "schema_types": f["schema_types"],
            "citation_samples": list(f.get("external_citation_samples") or [])[:3],
        },
        "recommendations": recs,
        "gated_signals": gated,
    }


# Technical accessibility: amount of content available without JavaScript and
# server-rendered HTML quality. Redirect chains and canonical tags also factor in.
# Thresholds: 0 pts for <50 words, 40 for <150, 60 for <300,
# 80 for <800, 90 for 800+. Penalty for long redirect chains.
def _technical(f: dict[str, Any]) -> dict[str, Any]:
    words = f.get("words_without_js", f["word_count"])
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
    gated: list[str] = []
    citations = _gate_int(f, int(f["external_citation_count"]), "external_citation_samples", "external_citations", gated)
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
    if citations >= 5:
        score += 20
    elif citations >= 1:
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
    return {"score": float(score), "evidence": {"has_author": f["has_author"], "author_credentials": f["author_credentials"], "has_date": f["has_publication_date"], "external_citations": citations, "schema_types": f["schema_types"], "canonical": bool(f.get("canonical")), "robots_noindex": "noindex" in (f.get("robots_meta") or "").lower()}, "recommendations": recs, "gated_signals": gated}


def score_page(f: dict[str, Any], skip_dimensions: set[str] | None = None) -> dict[str, Any]:
    skip = skip_dimensions or set()
    scorers = {
        "citability": _citability,
        "structural_readability": _structural,
        "multimodal_content": _multimodal,
        "authority_and_brand_signals": _authority,
        "technical_accessibility": _technical,
        "schema_analysis": _schema_analysis,
        "eeat": _eeat,
    }
    weights_for_score = {**WEIGHTS, "content_depth": CONTENT_WEIGHT}
    cats: dict[str, Any] = {}
    for name, fn in scorers.items():
        if name in skip:
            cats[name] = {"score": None, "evidence": {}, "recommendations": [], "skipped": True}
        else:
            cats[name] = fn(f)
    content_depth = _content_depth(f)
    cats["content_depth"] = (
        {"score": float(content_depth), "evidence": _content_depth_evidence(f), "recommendations": []}
        if content_depth is not None
        else {"score": None, "evidence": {}, "recommendations": [], "skipped": True,
              "scoring_skipped_reason": "content-extraction data absent"}
    )
    dims = {k: (v["score"] if v.get("score") is not None else None) for k, v in cats.items()}
    scored_dims = {k: v for k, v in dims.items() if v is not None}
    total_weight = sum(weights_for_score[k] for k in scored_dims)
    page_score = round(sum(dims[k] * weights_for_score[k] for k in scored_dims) / total_weight, 1) if scored_dims else None
    recs: list[str] = []
    for v in cats.values():
        recs.extend(v.get("recommendations", []))
    scored_core = [k for k in WEIGHTS if dims.get(k) is not None]
    missing_core = [k for k in WEIGHTS if dims.get(k) is None]
    gated_signals = sorted({s for v in cats.values() for s in (v.get("gated_signals") or [])})
    return {
        "score": page_score,
        "categories": cats,
        "dimensions": dims,
        "recommendations": recs,
        "scored_dimensions": sorted(scored_dims.keys()),
        "missing_dimensions": sorted(missing_core),
        "score_partial": len(scored_core) < len(WEIGHTS),
        "content_depth_score": dims.get("content_depth"),
        "gated_signals": gated_signals,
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

    robots_parser = _robots_parser(root)
    ai_crawlers_blocked = []
    for crawler in ("GPTBot", "ClaudeBot", "Google-Extended"):
        if _is_crawler_blocked(robots_parser, crawler, "/"):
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
            "parser": "urllib.robotparser",
            "rfc9309_limitation": "urllib.robotparser implements common robots.txt rules but is not a complete RFC 9309 implementation; non-standard extensions may not be supported.",
        },
        "parser": "urllib.robotparser",
        "rfc9309_limitation": "urllib.robotparser implements common robots.txt rules but is not a complete RFC 9309 implementation; non-standard extensions may not be supported.",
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
    parser = _robots_parser(root)
    results = {}
    for name, tier in AI_BOTS:
        blocked = _is_crawler_blocked(parser, name, "/")
        results[name] = {"tier": tier, "status": "blocked" if blocked else "allowed"}
    wildcard_blocked = _is_crawler_blocked(parser, "*", "/")
    allowed = sum(1 for v in results.values() if v["status"] == "allowed")
    total = len(results)
    return {
        "access_rate": round(allowed / total * 100, 1) if total else 100.0,
        "allowed": allowed,
        "blocked": total - allowed,
        "bots": results,
        "wildcard_blocked": wildcard_blocked,
        "parser": "urllib.robotparser",
        "rfc9309_limitation": "urllib.robotparser implements common robots.txt rules but is not a complete RFC 9309 implementation; non-standard extensions may not be supported.",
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
        engines[name] = None
    return {"status": "not_measured", "engines": engines, "evidence": agg}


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
    status = "not_measured"
    chatgpt_query = start_url
    if dfs and dfs.get("status") == "measured":
        engines["ChatGPT"] = dfs["chatgpt_score"]
        status = "measured+not_measured"
        engines["ChatGPT"] = dfs.get("chatgpt_score")
    else:
        engines["ChatGPT"] = None
    return {
        "status": status,
        "engines": engines,
        "dataforseo": dfs,
        "chatgpt_query": chatgpt_query,
        "evidence": heuristic.get("evidence"),
    }


# ---------------------------------------------------------------------------
# Optional external platform checks (site-level, opt-in, fail-open)
# ---------------------------------------------------------------------------
# External checks are intentionally site-level and opt-in so a default audit
# stays fast and free.  Each adapter returns a normalized result and never
# raises; missing credentials, quota errors, timeouts, and network failures
# become "not_checked" or "unavailable" with a reason.

EXTERNAL_CHECK_TIMEOUT_DEFAULT = 15.0
EXTERNAL_CHECK_MAX_CONCURRENCY_DEFAULT = 3
EXTERNAL_CHECK_MAX_URLS_DEFAULT = 3


def _external_setting(name: str, default: Any) -> Any:
    return getattr(settings, name, default)


def _external_result(
    name: str,
    checked: bool,
    status: str,
    score: float | None = None,
    evidence: dict[str, Any] | None = None,
    recommendations: list[str] | None = None,
    note: str | None = None,
    duration_ms: float | None = None,
) -> dict[str, Any]:
    """Build a normalized external-check result.

    statuses: measured, not_checked, unavailable.  checked=True means an adapter
    ran; status not_checked means the check was intentionally skipped.
    """
    return {
        "name": name,
        "checked": bool(checked),
        "status": status,
        "score": float(score) if score is not None else None,
        "evidence": evidence or {},
        "recommendations": recommendations or [],
        "note": note,
        "duration_ms": duration_ms,
    }


def _parse_platforms(raw: Any) -> list[str]:
    if isinstance(raw, str):
        return [p.strip().lower() for p in raw.split(",") if p.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(p).strip().lower() for p in raw if str(p).strip()]
    return []


def _check_youtube(start_url: str, pages: list[dict[str, Any]], timeout: float, max_urls: int) -> dict[str, Any]:
    """YouTube Data API v3 search for the site domain (one search.list call)."""
    api_key = str(getattr(settings, "YOUTUBE_API_KEY", "") or "")
    if not api_key:
        return _external_result("youtube", False, "not_checked", note="YOUTUBE_API_KEY is not set; enable the YouTube check and configure a key.")
    query = urlparse(start_url).netloc
    started = time.perf_counter()
    try:
        resp = requests.get(
            "https://www.googleapis.com/youtube/v3/search",
            params={"part": "snippet", "type": "video", "q": query, "maxResults": 5, "key": api_key},
            headers={"User-Agent": USER_AGENT},
            timeout=timeout,
            allow_redirects=True,
        )
    except Exception as exc:  # noqa: BLE001
        return _external_result("youtube", True, "unavailable", note=f"YouTube request failed: {exc}", duration_ms=round((time.perf_counter() - started) * 1000, 1))
    if resp.status_code != 200:
        return _external_result("youtube", True, "unavailable", evidence={"http_status": resp.status_code}, note="YouTube API returned a non-200 response (quota/auth/rate limit).", duration_ms=round((time.perf_counter() - started) * 1000, 1))
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return _external_result("youtube", True, "unavailable", note="YouTube API returned malformed JSON.", duration_ms=round((time.perf_counter() - started) * 1000, 1))
    items = data.get("items") or []
    channels = {item.get("snippet", {}).get("channelId") for item in items if isinstance(item, dict) and isinstance(item.get("snippet"), dict)}
    score = min(100.0, len(items) * 20.0)
    recs = []
    if not items:
        recs.append("No YouTube videos found for the domain; consider creating/linking a relevant channel.")
    return _external_result(
        "youtube", True, "measured", score=score,
        evidence={"query": query, "results": len(items), "channels": len(channels)},
        recommendations=recs,
        note="YouTube Data API search is quota-limited; results reflect one search call.",
        duration_ms=round((time.perf_counter() - started) * 1000, 1),
    )


def _check_wikipedia(start_url: str, pages: list[dict[str, Any]], timeout: float, max_urls: int) -> dict[str, Any]:
    """Wikipedia Action API search for the site domain (free, no key)."""
    started = time.perf_counter()
    title = urlparse(start_url).netloc.replace(".", "_")
    try:
        resp = requests.get(
            "https://en.wikipedia.org/w/api.php",
            params={"action": "query", "list": "search", "srsearch": title, "format": "json", "srlimit": 3},
            headers={"User-Agent": WIKIPEDIA_USER_AGENT},
            timeout=timeout,
            allow_redirects=True,
        )
    except Exception as exc:  # noqa: BLE001
        return _external_result("wikipedia", True, "unavailable", note=f"Wikipedia request failed: {exc}", duration_ms=round((time.perf_counter() - started) * 1000, 1))
    if resp.status_code != 200:
        return _external_result("wikipedia", True, "unavailable", evidence={"http_status": resp.status_code}, note="Wikipedia API returned a non-200 response (rate limit).", duration_ms=round((time.perf_counter() - started) * 1000, 1))
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return _external_result("wikipedia", True, "unavailable", note="Wikipedia API returned malformed JSON.", duration_ms=round((time.perf_counter() - started) * 1000, 1))
    results = (data.get("query") or {}).get("search") or []
    score = min(100.0, len(results) * 33.33)
    recs = []
    if not results:
        recs.append("No Wikipedia article found for the domain; consider establishing a verifiable entity page.")
    return _external_result(
        "wikipedia", True, "measured", score=score,
        evidence={"query": title, "results": len(results)},
        recommendations=recs,
        note="Wikipedia search is informational; absence of an article is not a ranking penalty.",
        duration_ms=round((time.perf_counter() - started) * 1000, 1),
    )


def _check_pagespeed(start_url: str, pages: list[dict[str, Any]], timeout: float, max_urls: int) -> dict[str, Any]:
    """Google PageSpeed Insights (Lighthouse) for up to max_urls.

    Requires GOOGLE_PAGESPEED_API_KEY; keyless calls currently return HTTP 429
    against a shared quota.  One URL per call; runs sequentially to respect quota.
    """
    api_key = str(getattr(settings, "GOOGLE_PAGESPEED_API_KEY", "") or "")
    if not api_key:
        return _external_result("pagespeed", False, "not_checked", note="GOOGLE_PAGESPEED_API_KEY is not set; enable the PageSpeed check and configure a key.")
    urls = [start_url] + [p["url"] for p in pages[: max(0, max_urls - 1)]]
    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    started = time.perf_counter()
    for url in urls:
        try:
            resp = requests.get(
                "https://www.googleapis.com/pagespeedonline/v5/runPagespeed",
                params=[("url", url), ("key", api_key), ("strategy", "mobile"), ("category", "performance"), ("category", "seo")],
                headers={"User-Agent": USER_AGENT},
                timeout=timeout,
                allow_redirects=True,
            )
        except Exception as exc:  # noqa: BLE001
            errors.append({"url": url, "error": str(exc)})
            continue
        if resp.status_code != 200:
            errors.append({"url": url, "http_status": resp.status_code})
            continue
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001
            errors.append({"url": url, "error": "malformed JSON"})
            continue
        lighthouse = data.get("lighthouseResult") or {}
        categories = lighthouse.get("categories") or {}
        scores = {}
        for name in ("performance", "seo", "accessibility", "best-practices"):
            cat = categories.get(name) or {}
            score = cat.get("score")
            scores[name] = round(float(score) * 100, 1) if isinstance(score, (int, float)) else None
        results.append({"url": url, "scores": scores, "lighthouse_version": lighthouse.get("lighthouseVersion")})
    if not results:
        return _external_result("pagespeed", True, "unavailable", evidence={"errors": errors[:10]}, note="PageSpeed Insights returned no usable results (quota/auth/timeout).", duration_ms=round((time.perf_counter() - started) * 1000, 1))
    perf_values = [r["scores"].get("performance") for r in results if r["scores"].get("performance") is not None]
    avg_perf = round(sum(perf_values) / len(perf_values), 1) if perf_values else None
    recs = []
    if avg_perf is not None and avg_perf < 50:
        recs.append("Improve mobile performance (Lighthouse performance < 50).")
    return _external_result(
        "pagespeed", True, "measured", score=avg_perf,
        evidence={"urls": results, "errors": errors[:10], "average_performance": avg_perf},
        recommendations=recs,
        note="Lighthouse scores vary between runs and are lab data, not a ranking guarantee.",
        duration_ms=round((time.perf_counter() - started) * 1000, 1),
    )


def _check_reddit(start_url: str, pages: list[dict[str, Any]], timeout: float, max_urls: int) -> dict[str, Any]:
    """Reddit is opt-in and OAuth-gated; public API access has been closing.

    Default is not_checked to avoid unauthenticated scraping and ToS risk.
    """
    return _external_result(
        "reddit", False, "not_checked",
        note="Reddit public Data API access is closing/requires OAuth approval; not checked by default. Configure an approved OAuth client to enable.",
    )


def _check_linkedin(start_url: str, pages: list[dict[str, Any]], timeout: float, max_urls: int) -> dict[str, Any]:
    """LinkedIn has no suitable free public reading API; never scrape."""
    return _external_result(
        "linkedin", False, "not_checked",
        note="No suitable free public LinkedIn reading API; not checked. Do not scrape.",
    )


EXTERNAL_CHECK_REGISTRY: dict[str, Callable[..., dict[str, Any]]] = {
    "youtube": _check_youtube,
    "wikipedia": _check_wikipedia,
    "pagespeed": _check_pagespeed,
    "reddit": _check_reddit,
    "linkedin": _check_linkedin,
}


async def _run_external_check_one(
    name: str,
    start_url: str,
    pages: list[dict[str, Any]],
    timeout: float,
    max_urls: int,
    sem: asyncio.Semaphore,
) -> dict[str, Any]:
    adapter = EXTERNAL_CHECK_REGISTRY.get(name)
    if adapter is None:
        return _external_result(name, False, "not_checked", note="No adapter registered for this platform.")
    started = time.perf_counter()
    try:
        async with sem:
            result = await asyncio.to_thread(adapter, start_url, pages, timeout, max_urls)
    except Exception as exc:  # noqa: BLE001
        return _external_result(name, True, "unavailable", note=f"External check failed: {exc}", duration_ms=round((time.perf_counter() - started) * 1000, 1))
    result["duration_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return result


async def run_external_checks(
    start_url: str,
    pages: list[dict[str, Any]],
    platforms: list[str],
    timeout: float,
    max_concurrency: int,
    max_urls: int,
) -> list[dict[str, Any]]:
    """Run enabled external checks with a bounded semaphore and fail-open results."""
    unknown = [p for p in platforms if p not in EXTERNAL_CHECK_REGISTRY]
    enabled = [p for p in platforms if p in EXTERNAL_CHECK_REGISTRY]
    results: list[dict[str, Any]] = []
    if enabled:
        sem = asyncio.Semaphore(max(1, max_concurrency))
        tasks = [
            _run_external_check_one(name, start_url, pages, timeout, max_urls, sem)
            for name in enabled
        ]
        gathered = await asyncio.gather(*tasks, return_exceptions=True)
        for name, result in zip(enabled, gathered):
            if isinstance(result, dict):
                results.append(result)
            else:
                results.append(_external_result(name, True, "unavailable", note=f"External check failed unexpectedly: {result}"))
    for name in dict.fromkeys(unknown):
        results.append(_external_result(name, False, "not_checked", note="Unknown/unsupported platform; no adapter registered."))
    return results


# ---------------------------------------------------------------------------
# Per-page and aggregate metrics
# ---------------------------------------------------------------------------

def compute_page_metrics(f: dict[str, Any], scored: dict[str, Any], page: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build a compact per-page metrics block from features and category scores."""
    page = page or {}
    image_count = int(f.get("image_count") or 0)
    images_with_alt = int(f.get("images_with_alt") or 0)
    return {
        "url": f.get("url"),
        "status_code": f.get("status_code"),
        "word_count": f.get("word_count"),
        "paragraph_count": f.get("paragraph_count"),
        "heading_count": len(f.get("headings") or []),
        "question_heading_count": len(f.get("question_headings") or []),
        "answer_block_count": f.get("answer_block_count"),
        "list_count": f.get("list_count"),
        "table_count": f.get("table_count"),
        "faq_count": f.get("faq_count"),
        "image_count": image_count,
        "images_with_alt": images_with_alt,
        "images_without_alt": f.get("images_without_alt"),
        "image_alt_ratio": round(images_with_alt / image_count, 2) if image_count else None,
        "video_count": f.get("video_count"),
        "external_citation_count": f.get("external_citation_count"),
        "schema_entity_count": len(f.get("schema_entities") or []),
        "schema_valid": f.get("schema_valid"),
        "canonical_present": bool(f.get("canonical")),
        "robots_noindex": "noindex" in (f.get("robots_meta") or "").lower(),
        "redirect_hops": len(f.get("redirect_chain") or []),
        "author_name": f.get("author_name"),
        "publication_date": f.get("publication_date"),
        "modified_date": f.get("modified_date"),
        # Phase 2 content extraction (additive)
        "main_content_word_count": f.get("main_content_word_count"),
        "main_content_paragraph_count": f.get("main_content_paragraph_count"),
        "boilerplate_word_count": f.get("boilerplate_word_count"),
        "boilerplate_ratio": f.get("boilerplate_ratio"),
        "content_extraction_method": f.get("content_extraction_method"),
        "answerable_block_count": f.get("answerable_block_count"),
        "qa_pair_count": f.get("qa_pair_count"),
    }


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 1) if values else None


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return round((ordered[mid - 1] + ordered[mid]) / 2, 1)


def compute_site_metrics(
    scored_pages: list[dict[str, Any]],
    page_metrics: list[dict[str, Any]],
    external_results: list[dict[str, Any]] | None = None,
    pages_discovered: int | None = None,
) -> dict[str, Any]:
    """Aggregate metrics across analyzed pages (O(pages), no extra fetches)."""
    analyzed = [p for p in scored_pages if p.get("score") is not None]
    discovered = pages_discovered if pages_discovered is not None else len(scored_pages)
    scores = [float(p["score"]) for p in analyzed]
    dimensions = list(WEIGHTS.keys())
    content_depth_vals = [p["dimensions"].get("content_depth") for p in analyzed if p.get("dimensions", {}).get("content_depth") is not None]
    if content_depth_vals:
        dimensions = dimensions + ["content_depth"]
    dimension_values = {
        d: [float(p["dimensions"][d]) for p in analyzed if p.get("dimensions", {}).get(d) is not None]
        for d in dimensions
    }
    image_counts = [int(m["image_count"]) for m in page_metrics if m.get("image_count") is not None]
    alt_counts = [int(m["images_with_alt"]) for m in page_metrics if m.get("images_with_alt") is not None]
    noindex_pages = sum(1 for m in page_metrics if m.get("robots_noindex"))
    redirect_pages = sum(1 for m in page_metrics if (m.get("redirect_hops") or 0) >= 3)
    schema_pages = sum(1 for m in page_metrics if m.get("schema_valid"))
    canonical_pages = sum(1 for m in page_metrics if m.get("canonical_present"))
    author_pages = sum(1 for m in page_metrics if m.get("author_name"))
    n_pages = len(page_metrics) or 1
    external_statuses = {r.get("name"): r.get("status") for r in (external_results or []) if isinstance(r, dict)}
    return {
        "pages_discovered": discovered,
        "pages_analyzed": len(analyzed),
        "page_score_mean": _mean(scores),
        "page_score_min": min(scores) if scores else None,
        "page_score_max": max(scores) if scores else None,
        "page_score_median": _median(scores),
        "dimension_averages": {d: _mean(dimension_values[d]) for d in dimensions},
        "coverage": {
            "schema_valid": round(schema_pages / n_pages * 100, 1),
            "canonical_present": round(canonical_pages / n_pages * 100, 1),
            "author_name": round(author_pages / n_pages * 100, 1),
            "robots_noindex": round(noindex_pages / n_pages * 100, 1),
            "long_redirect_chains": round(redirect_pages / n_pages * 100, 1),
        },
        "image_metrics": {
            "total_images": sum(image_counts),
            "images_with_alt": sum(alt_counts),
            "images_without_alt": max(0, sum(image_counts) - sum(alt_counts)),
        },
        "external_checks": external_statuses,
    }

# ---------------------------------------------------------------------------
# Async Playwright rendering + crawl
# ---------------------------------------------------------------------------

async def _render_page_async(url: str) -> dict[str, Any]:
    """Render a page with Playwright and return a structured result.

    Captures page.goto() response: status, final URL, redirect chain, content type.
    On timeout/network/empty-render error, returns error detail and html=None so
    the caller can fall back to raw with render_fallback=true.
    """
    pool = BrowserPool.get_instance()
    async with pool.get_page() as page:
        if page is None:
            return {
                "html": None,
                "status": 0,
                "final_url": url,
                "redirect_chain": [],
                "content_type": "",
                "error": "no browser page available",
            }
        try:
            response = await page.goto(url, wait_until="domcontentloaded", timeout=15000)
            # Give JS a brief moment to render, but don't wait for networkidle
            # (which hangs on pages with analytics, ads, or long-polling).
            try:
                await page.wait_for_timeout(1500)
            except Exception:  # noqa: BLE001
                pass
            final_url = page.url
            redirect_chain: list[str] = []
            req = response.request if response else None
            seen_reqs: set = set()
            while req is not None:
                prev = getattr(req, "redirected_from", None)
                if prev is None or prev in seen_reqs:
                    break
                seen_reqs.add(req)
                redirect_chain.insert(0, prev.url)
                req = prev
            content_type = ""
            if response:
                headers = response.headers or {}
                content_type = headers.get("content-type", "") or ""
            html = await page.content()
            return {
                "html": html,
                "status": response.status if response else 0,
                "final_url": final_url,
                "redirect_chain": redirect_chain,
                "content_type": content_type,
                "error": None,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "html": None,
                "status": 0,
                "final_url": url,
                "redirect_chain": [],
                "content_type": "",
                "error": f"{type(exc).__name__}: {exc}",
            }


def _same_host(url: str, root_host: str) -> bool:
    """Compare hosts, normalizing www. prefix."""
    netloc = urlparse(url).netloc.lower()
    root = root_host.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    if root.startswith("www."):
        root = root[4:]
    return netloc == root


def _fetch_sitemap_urls(root_url: str, max_urls: int = 500) -> list[str]:
    """Try to discover URLs from common sitemap locations.

    Checks /sitemap.xml, /sitemap_index.xml, /sitemap.xml.gz (skipped),
    and robots.txt Sitemap: directives. Returns deduplicated same-host URLs.
    """
    root = root_url.rstrip("/")
    parsed_root = urlparse(root)
    root_host = parsed_root.netloc
    candidates: list[str] = []
    # robots.txt Sitemap directives
    try:
        robots_resp = requests.get(root + "/robots.txt", headers={"User-Agent": USER_AGENT}, timeout=10, allow_redirects=True)
        if robots_resp.status_code == 200:
            for line in robots_resp.text.splitlines():
                line = line.strip()
                if line.lower().startswith("sitemap:"):
                    sm_url = line.split(":", 1)[1].strip() if ":" in line else ""
                    if sm_url:
                        candidates.append(sm_url)
    except Exception:  # noqa: BLE001
        pass
    # Common sitemap locations
    for path in ("/sitemap.xml", "/sitemap_index.xml", "/sitemap1.xml", "/sitemap/sitemap.xml"):
        candidates.append(root + path)

    urls: list[str] = []
    seen: set[str] = set()
    for sm_url in candidates:
        if len(urls) >= max_urls:
            break
        try:
            resp = requests.get(sm_url, headers={"User-Agent": USER_AGENT}, timeout=15, allow_redirects=True)
            if resp.status_code != 200:
                continue
            text = resp.text or ""
            # Extract <loc>...</loc> entries (handles sitemap index and regular sitemaps)
            for match in re.finditer(r"<loc>\s*(.*?)\s*</loc>", text, re.I | re.S):
                loc = match.group(1).strip()
                if not loc:
                    continue
                if urlparse(loc).netloc.lower().replace("www.", "") != root_host.lower().replace("www.", ""):
                    continue
                try:
                    norm = vendor_crawl_site.normalize_url(loc) or loc
                except Exception:  # noqa: BLE001
                    norm = loc
                if norm not in seen:
                    seen.add(norm)
                    urls.append(norm)
                if len(urls) >= max_urls:
                    break
            # If this was a sitemap index, the <loc> entries point to child sitemaps;
            # fetch them too (one level deep).
            if "<sitemapindex" in text.lower():
                child_sitemaps = re.findall(r"<loc>\s*(.*?)\s*</loc>", text, re.I | re.S)
                for child in child_sitemaps[:10]:
                    if len(urls) >= max_urls:
                        break
                    try:
                        cresp = requests.get(child.strip(), headers={"User-Agent": USER_AGENT}, timeout=15, allow_redirects=True)
                        if cresp.status_code != 200:
                            continue
                        for m in re.finditer(r"<loc>\s*(.*?)\s*</loc>", cresp.text or "", re.I | re.S):
                            loc = m.group(1).strip()
                            if not loc:
                                continue
                            if urlparse(loc).netloc.lower().replace("www.", "") != root_host.lower().replace("www.", ""):
                                continue
                            try:
                                norm = vendor_crawl_site.normalize_url(loc) or loc
                            except Exception:  # noqa: BLE001
                                norm = loc
                            if norm not in seen:
                                seen.add(norm)
                                urls.append(norm)
                            if len(urls) >= max_urls:
                                break
                    except Exception:  # noqa: BLE001
                        continue
        except Exception:  # noqa: BLE001
            continue
    return urls[:max_urls]


async def _fetch_raw_async(url: str, http_sem: asyncio.Semaphore) -> dict[str, Any]:
    """Fetch raw HTML off the event loop, capturing status/final URL/redirects/content type."""
    async with http_sem:
        status, html, final_url, redirect_chain, content_type = await asyncio.to_thread(fetch_html, url)
        error = None if (status and html) else f"raw fetch failed (status={status})"
        return {
            "status": status,
            "html": html,
            "final_url": final_url or url,
            "redirect_chain": redirect_chain,
            "content_type": content_type,
            "error": error,
        }


_STOP = object()


async def _crawl_worker(
    queue: asyncio.Queue,
    seen: set,
    results: list,
    claim_lock: asyncio.Lock,
    claimed_count: list[int],
    max_pages: int,
    browser_sem: asyncio.Semaphore,
    http_sem: asyncio.Semaphore,
    on_event: Any = None,
) -> None:
    """Worker loop: pull a URL, claim a slot atomically, fetch raw + render,
    apply the raw/render matrix, extract features, enqueue child links."""
    while True:
        url = await queue.get()
        try:
            if url is _STOP:
                return
            # Atomic max_pages claim: count claimed pages including skipped/failed.
            async with claim_lock:
                if claimed_count[0] >= max_pages:
                    claimed_count[0] += 1
                    continue
                claimed_count[0] += 1
            seen.add(url)
            page_number = claimed_count[0]
            if on_event:
                try:
                    on_event("page_started", {
                        "url": url,
                        "page_number": page_number,
                        "total_pages": max_pages,
                    })
                except Exception:  # noqa: BLE001
                    pass
            # Rendering is the primary content source; raw is only for
            # technical-accessibility measurement (words_without_js).
            async with browser_sem:
                rendered_result = await _render_page_async(url)
            raw_result = await _fetch_raw_async(url, http_sem)

            raw_ok = _is_2xx_html(raw_result["status"], raw_result["content_type"])
            rendered_ok = _is_2xx_html(rendered_result["status"], rendered_result["content_type"]) and bool(rendered_result["html"])

            render_fallback = False
            render_error = bool(rendered_result["error"])
            content_source = "none"
            technical_source = "none"
            status_mismatch = False
            skipped = False
            skip_reason: str | None = None
            raw_non_html = (200 <= raw_result["status"] < 300) and not raw_ok
            non_html_render = (200 <= rendered_result["status"] < 300) and not rendered_ok and not render_error

            if rendered_ok:
                # Rendering succeeded — rendered HTML is always the content source.
                # Raw is used only for technical accessibility (words_without_js).
                content_source = "rendered"
                technical_source = "raw" if raw_ok else "none"
                # Status mismatch when raw and rendered disagree (different URL,
                # content type, or raw not being a valid 2xx HTML response).
                if not raw_ok or (raw_result["final_url"] != rendered_result["final_url"]
                                 or raw_result["content_type"] != rendered_result["content_type"]):
                    status_mismatch = True
            elif raw_ok:
                # Render failed but raw succeeded — fall back to raw.
                content_source = "raw"
                technical_source = "raw"
                render_fallback = True
                status_mismatch = True
                skip_reason = f"render_error: {rendered_result['error']}" if rendered_result["error"] else "render returned no HTML"
            else:
                # Both failed — skip.
                content_source = "none"
                technical_source = "none"
                skipped = True
                skip_reason = (
                    f"raw_status={raw_result['status']} raw_content_type={raw_result['content_type']} "
                    f"rendered_status={rendered_result['status']} render_error={rendered_result['error']}"
                )

            raw_word_count = _word_count(raw_result["html"]) if raw_ok else None
            rendered_word_count = _word_count(rendered_result["html"]) if rendered_ok else None

            if content_source == "rendered":
                html = rendered_result["html"]
                final_url = rendered_result["final_url"]
                status = rendered_result["status"]
                redirect_chain = rendered_result["redirect_chain"]
                content_type = rendered_result["content_type"]
            elif content_source == "raw":
                html = raw_result["html"]
                final_url = raw_result["final_url"]
                status = raw_result["status"]
                redirect_chain = raw_result["redirect_chain"]
                content_type = raw_result["content_type"]
            else:
                html = ""
                final_url = url
                status = 0
                redirect_chain = []
                content_type = ""

            features = None
            if html and content_source != "none":
                features = extract_page_features(html, final_url, status_code=status, redirect_chain=redirect_chain, content_type=content_type)
                features["raw_word_count"] = raw_word_count
                features["rendered_word_count"] = rendered_word_count
                features["words_without_js"] = raw_word_count
                features["raw_status"] = raw_result["status"]
                features["rendered_status"] = rendered_result["status"]
                features["raw_final_url"] = raw_result["final_url"]
                features["rendered_final_url"] = rendered_result["final_url"]
                features["raw_redirect_chain"] = raw_result["redirect_chain"]
                features["rendered_redirect_chain"] = rendered_result["redirect_chain"]
                features["raw_content_type"] = raw_result["content_type"]
                features["rendered_content_type"] = rendered_result["content_type"]
                features["render_fallback"] = render_fallback
                features["render_error"] = render_error
                features["status_mismatch"] = status_mismatch
                features["raw_non_html"] = raw_non_html
                features["non_html_render"] = non_html_render
                features["content_source"] = content_source
                features["technical_source"] = technical_source
                # NOTE: Do NOT skip pages based on rel=canonical.
                # A page with a canonical pointing elsewhere is still a real,
                # crawlable URL and must be scored for GEO/SEO audit purposes.
                # Content-level duplicates are detected separately in
                # _detect_content_duplicates() after scoring.
                canonical = features.get("canonical")
                if canonical and canonical not in seen:
                    seen.add(canonical)

            page_result = {
                "url": final_url,
                "status_code": status,
                "features": features,
                "raw_status": raw_result["status"],
                "raw_final_url": raw_result["final_url"],
                "raw_redirect_chain": raw_result["redirect_chain"],
                "raw_content_type": raw_result["content_type"],
                "raw_html": raw_result["html"],
                "raw_error": raw_result["error"],
                "raw_word_count": raw_word_count,
                "rendered_status": rendered_result["status"],
                "rendered_final_url": rendered_result["final_url"],
                "rendered_redirect_chain": rendered_result["redirect_chain"],
                "rendered_content_type": rendered_result["content_type"],
                "rendered_html": rendered_result["html"],
                "rendered_error": rendered_result["error"],
                "rendered_word_count": rendered_word_count,
                "render_fallback": render_fallback,
                "render_error": render_error,
                "status_mismatch": status_mismatch,
                "raw_non_html": raw_non_html,
                "non_html_render": non_html_render,
                "content_source": content_source,
                "technical_source": technical_source,
                "skipped": skipped,
                "skip_reason": skip_reason,
            }
            results.append(page_result)
            if on_event:
                try:
                    on_event("page_completed", {
                        "url": final_url if content_source != "none" else url,
                        "page_number": page_number,
                        "total_pages": max_pages,
                        "status_code": status if content_source != "none" else 0,
                        "skipped": skipped,
                        "content_source": content_source,
                        "pages_done": len(results),
                    })
                except Exception:  # noqa: BLE001
                    pass

            # Enqueue child links from the content-source HTML; stop once the cap is reached.
            if content_source != "none" and not skipped:
                async with claim_lock:
                    if claimed_count[0] < max_pages:
                        soup = BeautifulSoup(html, "html.parser")
                        root_host = urlparse(url).netloc
                        for a in soup.find_all("a", href=True):
                            href = urljoin(final_url, a["href"]).split("#")[0]
                            normalized_href = vendor_crawl_site.normalize_url(href) or href
                            if _same_host(href, root_host) and normalized_href not in seen:
                                seen.add(normalized_href)
                                queue.put_nowait(normalized_href)
        except Exception:  # noqa: BLE001
            logger.exception("GEO crawl worker failed for %s", url)
            results.append({"url": url, "status_code": 0, "features": None, "skipped": True, "skip_reason": "worker_exception"})
        finally:
            queue.task_done()


async def crawl_site_simple(
    start_url: str,
    max_pages: int = DEFAULT_MAX_PAGES,
    concurrency: int = 5,
    browser_concurrency: int = 5,
    http_concurrency: int = 5,
    on_event: Any = None,
) -> list[dict[str, Any]]:
    """BFS crawl with a dual-semaphore worker pool (mirrors crawler orchestrator).

    Each page is fetched raw AND rendered. Pages are claimed under a lock so the
    max_pages cap is never overshot under concurrency. Skipped/failed pages still
    count toward the cap.
    """
    queue: asyncio.Queue = asyncio.Queue()
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    claim_lock = asyncio.Lock()
    claimed_count: list[int] = [0]
    browser_sem = asyncio.Semaphore(max(1, browser_concurrency))
    http_sem = asyncio.Semaphore(max(1, http_concurrency))

    workers = [
        asyncio.create_task(_crawl_worker(queue, seen, results, claim_lock, claimed_count, max_pages, browser_sem, http_sem, on_event))
        for _ in range(max(1, concurrency))
    ]
    normalized_start = vendor_crawl_site.normalize_url(start_url) or start_url
    seen.add(normalized_start)

    # Seed the queue: try sitemap discovery first, then fall back to start URL.
    sitemap_urls = await asyncio.to_thread(_fetch_sitemap_urls, normalized_start, max_pages)
    if sitemap_urls:
        for u in sitemap_urls:
            if u not in seen:
                seen.add(u)
                queue.put_nowait(u)
        # Ensure start URL is included
        if normalized_start not in seen:
            seen.add(normalized_start)
            queue.put_nowait(normalized_start)
    else:
        queue.put_nowait(normalized_start)
    await queue.join()
    for _ in workers:
        queue.put_nowait(_STOP)
    await asyncio.gather(*workers, return_exceptions=True)
    return results


# ---------------------------------------------------------------------------
# Curated summary (evidence-first view for API/UI consumers)
# ---------------------------------------------------------------------------

GRADE_THRESHOLDS = [(90.0, "A"), (75.0, "B"), (60.0, "C"), (40.0, "D"), (0.0, "F")]
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}

# (regex matched against a recommendation text, issue id, title, severity)
ISSUE_CATALOG: list[tuple[str, str, str, str]] = [
    (r"^Add concise, self-contained answer passages", "missing_answer_passages", "No concise, quotable answer passages", "high"),
    (r"^Put the direct answer in the first 60 words", "answer_buried", "Direct answer not in the first 60 words", "high"),
    (r"^Attribute specific claims to sources", "claims_unattributed", "Claims are not attributed to sources", "medium"),
    (r"^Use 'X is/are", "no_clear_definitions", "No clear 'X is ...' definitions", "medium"),
    (r"^Include unique, sourced data points", "no_unique_statistics", "No unique data points/statistics", "medium"),
    (r"^Use question-based H2/H3 headings", "no_question_headings", "No question-based headings", "medium"),
    (r"^Shorten paragraphs", "long_paragraphs", "Paragraphs too long for AI parsing", "low"),
    (r"^Add lists or tables", "no_lists_or_tables", "No lists or tables for structured data", "low"),
    (r"^Add alt text to", "images_missing_alt", "Images missing alt text", "medium"),
    (r"^Add relevant images/video", "no_media", "No images or video", "low"),
    (r"^(Identify the author/expert|Declare an expert author)", "missing_author", "Author/credentials not identified", "medium"),
    (r"^Add publication(/| and )last-updated dates", "missing_dates", "No publication/updated dates", "medium"),
    (r"^(Cite primary/external sources|Cite authoritative external sources)", "no_citations", "No external source citations", "medium"),
    (r"^Add sameAs(/entity schema| links to authoritative profiles)", "missing_sameas", "No sameAs entity links", "medium"),
    (r"^Server-render more content", "js_only_content", "Little content available without JavaScript", "high"),
    (r"^Reduce redirect chains", "long_redirect_chain", "Long redirect chains", "medium"),
    (r"^(Fix invalid JSON-LD|Repair \d+ JSON-LD parse error)", "invalid_schema", "Invalid JSON-LD schema", "high"),
    (r"^(Add JSON-LD schema|Add Organization or Article schema)", "missing_schema", "No JSON-LD schema", "high"),
    (r"^Add a canonical URL", "missing_canonical", "No canonical URL", "medium"),
    (r"^Remove noindex", "noindex_page", "Page is noindex", "high"),
]


def _issue_meta(rec: str, dimension: str, dim_score: float | None) -> dict[str, Any]:
    for pattern, issue_id, title, severity in ISSUE_CATALOG:
        if re.search(pattern, rec, re.I):
            return {"id": issue_id, "title": title, "severity": severity}
    normalized = re.sub(r"\d+", "#", rec).strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "_", normalized).strip("_")[:60] or "other"
    score = 100.0 if dim_score is None else float(dim_score)
    severity = "high" if score < 50 else "medium" if score < 75 else "low"
    return {"id": f"{dimension}:{slug}", "title": rec, "severity": severity}


def compute_summary(result: dict[str, Any]) -> dict[str, Any]:
    """Short, evidence-first view of an audit result.

    Per-page evidence stays in result["pages"]; this block groups the
    recommendations into ranked issues with affected page counts, shows
    confidence in the score (coverage + partial scores + gated signals), and
    lists what was not assessed.
    """
    pages = [p for p in (result.get("pages") or []) if isinstance(p, dict)]
    scored = [p for p in pages if p.get("score") is not None]
    coverage = result.get("coverage") or {}
    pages_discovered = int(coverage.get("pages_discovered") or len(pages))
    pages_analyzed = int(coverage.get("pages_analyzed") or len(scored))
    pages_failed = int(coverage.get("pages_failed") or 0)
    score = result.get("score")
    grade = next((g for t, g in GRADE_THRESHOLDS if score is not None and float(score) >= t), None)

    partial_pages = sum(1 for p in scored if p.get("score_partial"))
    gated_pages = sum(1 for p in scored if p.get("gated_signals"))
    gated_signals = sorted({s for p in scored for s in (p.get("gated_signals") or [])})
    analyzed_ratio = pages_analyzed / pages_discovered if pages_discovered else 0.0
    if analyzed_ratio >= 0.8 and partial_pages == 0 and gated_pages == 0:
        confidence_level = "high"
    elif analyzed_ratio >= 0.5:
        confidence_level = "medium"
    else:
        confidence_level = "low"

    issues: dict[str, dict[str, Any]] = {}
    issue_pages: dict[str, set[str]] = {}
    for page in scored:
        for dim, cat in (page.get("categories") or {}).items():
            if not isinstance(cat, dict):
                continue
            dim_score = cat.get("score")
            for rec in cat.get("recommendations") or []:
                meta = _issue_meta(rec, dim, dim_score)
                entry = issues.get(meta["id"])
                if entry is None:
                    entry = issues[meta["id"]] = {
                        "id": meta["id"],
                        "title": meta["title"],
                        "severity": meta["severity"],
                        "dimension": dim,
                        "affected_pages": 0,
                        "affected_urls": [],
                        "fix": rec,
                        "evidence": None,
                    }
                # The same issue can be emitted by several dimensions on one
                # page (e.g. missing author in authority + eeat); count each
                # page once per issue.
                seen = issue_pages.setdefault(meta["id"], set())
                url = page.get("url")
                if url not in seen:
                    seen.add(url)
                    entry["affected_pages"] += 1
                    if len(entry["affected_urls"]) < 5:
                        entry["affected_urls"].append(url)
                if entry["evidence"] is None:
                    entry["evidence"] = {
                        "url": page.get("url"),
                        "dimension_score": dim_score,
                        "observed": cat.get("evidence") or {},
                    }
    top_issues = sorted(
        issues.values(),
        key=lambda i: (SEVERITY_ORDER.get(i["severity"], 3), -i["affected_pages"], i["id"]),
    )
    for issue in top_issues:
        issue["share_of_pages"] = round(issue["affected_pages"] / pages_analyzed * 100, 1) if pages_analyzed else None

    dimensions = {k: v for k, v in (result.get("score_dimensions") or {}).items() if v is not None}
    weakest = sorted(dimensions, key=lambda k: dimensions[k])[:3]

    not_assessed = ["external_platforms"] if not result.get("external_checks_enabled") else []
    if (result.get("ai_platform_readiness") or {}).get("status") == "not_measured":
        not_assessed.append("ai_platform_readiness (not measured per engine)")

    return {
        "score": score,
        "grade": grade,
        "confidence": {
            "level": confidence_level,
            "pages_analyzed": pages_analyzed,
            "pages_discovered": pages_discovered,
            "pages_failed": pages_failed,
            "partial_score_pages": partial_pages,
            "pages_with_gated_signals": gated_pages,
            "gated_signals": gated_signals,
        },
        "dimension_scores": dimensions,
        "weakest_dimensions": weakest,
        "top_issues": top_issues[:10],
        "total_issues_found": len(top_issues),
        "not_assessed": not_assessed,
        "caveats": [
            "Score is heuristic prioritization, not a predicted citation rate.",
            "A heuristic signal earns no points unless a concrete evidence sample was recorded.",
        ],
    }


def generate_report(data: dict[str, Any]) -> str:
    lines = ["# GEO-ANALYSIS.md", "", f"**URL:** {data.get('start_url')}", f"**GEO Readiness Score: {data.get('score')}/100**", ""]
    summary = data.get("summary") or {}
    if summary:
        conf = summary.get("confidence") or {}
        lines += ["## Summary", f"- grade: {summary.get('grade')}  confidence: {conf.get('level')}  ({conf.get('pages_analyzed')}/{conf.get('pages_discovered')} pages scored)"]
        if summary.get("weakest_dimensions"):
            lines.append(f"- weakest dimensions: {', '.join(str(d) for d in summary['weakest_dimensions'])}")
        for issue in summary.get("top_issues") or []:
            lines.append(f"- [{issue.get('severity')}] {issue.get('title')} — {issue.get('affected_pages')} page(s) — {issue.get('fix')}")
        lines.append("")
    lines.append("## Score dimensions")
    for k, v in (data.get("score_dimensions") or {}).items():
        lines.append(f"- {k}: {v}")
    lines += ["", "## Coverage"]
    for k, v in (data.get("coverage") or {}).items():
        lines.append(f"- {k}: {v}")

    metrics = data.get("metrics") or {}
    lines += ["", "## Site metrics"]
    lines.append(f"- pages analyzed: {metrics.get('pages_analyzed')} / {metrics.get('pages_discovered')}")
    lines.append(f"- page score mean/min/max/median: {metrics.get('page_score_mean')} / {metrics.get('page_score_min')} / {metrics.get('page_score_max')} / {metrics.get('page_score_median')}")
    for d, v in (metrics.get("dimension_averages") or {}).items():
        lines.append(f"- {d} average: {v}")
    for k, v in (metrics.get("coverage") or {}).items():
        lines.append(f"- coverage {k}: {v}%")
    image_metrics = metrics.get("image_metrics") or {}
    lines.append(f"- images: total={image_metrics.get('total_images')} with_alt={image_metrics.get('images_with_alt')} without_alt={image_metrics.get('images_without_alt')}")
    lines += ["", "## External platform checks"]
    external = data.get("external_platforms") or []
    if not external:
        lines.append("- none enabled (default: local evidence only)")
    for r in external:
        lines.append(f"- {r.get('name')}: {r.get('status')} (checked={r.get('checked')}, score={r.get('score')}, duration_ms={r.get('duration_ms')})")
        if r.get("note"):
            lines.append(f"  - note: {r.get('note')}")
        for rec in r.get("recommendations") or []:
            lines.append(f"  - {rec}")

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
        prov = p.get("provenance") or {}
        if p.get("score") is None:
            lines.append(f"### {p.get('url')} — SKIPPED (reason: {p.get('skip_reason') or 'no score'}) (raw_status: {p.get('raw_status') or prov.get('raw_status')}, rendered_status: {p.get('rendered_status') or prov.get('rendered_status')})")
            continue
        flags = []
        if p.get("render_fallback") or prov.get("render_fallback"):
            flags.append("render_fallback")
        if p.get("status_mismatch") or prov.get("status_mismatch"):
            flags.append("status_mismatch")
        if p.get("score_partial"):
            flags.append("score_partial")
        flag_str = f" [{', '.join(flags)}]" if flags else ""
        lines.append(f"### {p.get('url')} — score {p.get('score')} (words: {p.get('word_count')}, status: {p.get('status_code_http')}){flag_str}")
        lines.append(f"- content_source: {p.get('content_source') or prov.get('content_source')}  technical_source: {p.get('technical_source') or prov.get('technical_source')}  raw_status: {p.get('raw_status') or prov.get('raw_status')}  rendered_status: {p.get('rendered_status') or prov.get('rendered_status')}")
        if p.get("page_type"):
            lines.append(f"- page_type: {p['page_type']} (confidence {p.get('page_confidence')})")
        if p.get("content_depth_score") is not None:
            lines.append(f"- content_depth_score: {p['content_depth_score']}")
        if p.get("raw_final_url") or prov.get("raw_final_url"):
            lines.append(f"- raw_final_url: {p.get('raw_final_url') or prov.get('raw_final_url')}  rendered_final_url: {p.get('rendered_final_url') or prov.get('rendered_final_url')}")
        lines.append(f"- raw_words: {p.get('raw_word_count') or prov.get('raw_word_count')}  rendered_words: {p.get('rendered_word_count') or prov.get('rendered_word_count')}  words_without_js: {p.get('words_without_js') or prov.get('words_without_js')}")
        if p.get("missing_dimensions"):
            lines.append(f"- missing_dimensions: {', '.join(p.get('missing_dimensions') or [])}")
        if p.get("canonical"):
            lines.append(f"- canonical: {p['canonical']}")
        if p.get("robots_meta"):
            lines.append(f"- robots: {p['robots_meta']}")
        lines.append(f"- redirect_hops: {p.get('redirect_hops', 0)}  schema_valid: {p.get('schema_valid', True)}  schema_types: {', '.join(p.get('schema_types', []))}")
        metrics = p.get("metrics") or {}
        lines.append(f"- metrics: words={metrics.get('word_count')} paragraphs={metrics.get('paragraph_count')} headings={metrics.get('heading_count')} answer_blocks={metrics.get('answer_block_count')} images={metrics.get('image_count')} (alt {metrics.get('images_with_alt')}) videos={metrics.get('video_count')} tables={metrics.get('table_count')} lists={metrics.get('list_count')} faq={metrics.get('faq_count')} citations={metrics.get('external_citation_count')} schema_entities={metrics.get('schema_entity_count')} noindex={metrics.get('robots_noindex')}")
        for cat_name, cat in (p.get("categories") or {}).items():
            ev = cat.get("evidence") or {}
            lines.append(f"- **{cat_name}**: {cat['score']} {ev}")
            for r in cat.get("recommendations", []):
                lines.append(f"  - {r}")
    dups = data.get("near_duplicate_groups") or []
    if dups:
        lines += ["", "## Content duplicates"]
        lines.append(f"- near_duplicate_groups: {len(dups)}")
        for g in dups:
            lines.append(f"- group {g['group_id']}: {g['size']} pages (similarity {g['similarity']}) representative {g['representative_url']}")
            for u in g["member_urls"]:
                lines.append(f"  - {u}")
    lines += ["", "## Notes & caveats"]
    lines.append("- Scores are heuristic prioritization, not predicted citation rates.")
    lines.append("- Content features come from rendered HTML when it is a 2xx HTML response; technical accessibility uses raw HTML. When raw is not 2xx HTML, technical is skipped and the page score is renormalized over scored dimensions (score_partial=true).")
    lines.append("- llms.txt is not a Google Search ranking or AI citation signal; it mainly helps live agent navigation.")
    lines.append("- External platform checks are optional, site-level, and default to local evidence only.")
    lines.append("- Missing or unavailable optional checks are reported as not_checked/unavailable and do not fail the audit.")
    lines.append("- robots.txt is parsed with urllib.robotparser (per-agent and User-agent: *); it is not a complete RFC 9309 implementation.")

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
    def __init__(self, max_pages: int = DEFAULT_MAX_PAGES, concurrency: int = 5, browser_concurrency: int = 5, http_concurrency: int = 5, external_checks: list[str] | None = None, external_timeout: float | None = None, external_max_concurrency: int | None = None, external_max_urls: int | None = None):
        self.max_pages = max_pages
        self.concurrency = concurrency
        self.browser_concurrency = browser_concurrency
        self.http_concurrency = http_concurrency
        self.external_checks = external_checks
        self.external_timeout = float(external_timeout if external_timeout is not None else _external_setting("GEO_EXTERNAL_TIMEOUT_SECONDS", EXTERNAL_CHECK_TIMEOUT_DEFAULT))
        self.external_max_concurrency = int(external_max_concurrency if external_max_concurrency is not None else _external_setting("GEO_EXTERNAL_MAX_CONCURRENCY", EXTERNAL_CHECK_MAX_CONCURRENCY_DEFAULT))
        self.external_max_urls = int(external_max_urls if external_max_urls is not None else _external_setting("GEO_EXTERNAL_MAX_URLS", EXTERNAL_CHECK_MAX_URLS_DEFAULT))

    def _external_platforms(self) -> list[str]:
        selected = self.external_checks
        if selected is None:
            if not _external_setting("GEO_EXTERNAL_CHECKS_ENABLED", False):
                return []
            selected = _parse_platforms(_external_setting("GEO_EXTERNAL_PLATFORMS", ""))
        return list(dict.fromkeys(p for p in selected if p))

    async def run_audit_async(self, start_url: str, on_event=None) -> dict[str, Any]:
        if not 1 <= self.max_pages <= MAX_PAGES:
            raise ValueError(f"max_pages must be between 1 and {MAX_PAGES}")
        if on_event:
            on_event("crawl_started", {"start_url": start_url, "max_pages": self.max_pages})
        pages = await crawl_site_simple(start_url, max_pages=self.max_pages, concurrency=self.concurrency, browser_concurrency=self.browser_concurrency, http_concurrency=self.http_concurrency, on_event=on_event)
        if on_event:
            on_event("crawl_completed", {"pages_done": len(pages)})

        scored_pages = []
        page_metrics = []
        skipped_pages: list[dict[str, Any]] = []
        pages_failed = 0
        pages_rendered_fallback = 0
        for p in pages:
            if p.get("skipped") or not p.get("features"):
                pages_failed += 1
                skipped_pages.append({
                    "url": p.get("url"),
                    "status_code": p.get("status_code"),
                    "score": None,
                    "skip_reason": p.get("skip_reason"),
                    "reason": p.get("skip_reason"),
                    "raw_status": p.get("raw_status"),
                    "rendered_status": p.get("rendered_status"),
                    "raw_final_url": p.get("raw_final_url"),
                    "rendered_final_url": p.get("rendered_final_url"),
                    "raw_word_count": p.get("raw_word_count"),
                    "rendered_word_count": p.get("rendered_word_count"),
                    "render_fallback": p.get("render_fallback"),
                    "render_error": p.get("render_error"),
                    "status_mismatch": p.get("status_mismatch"),
                    "content_source": p.get("content_source"),
                    "technical_source": p.get("technical_source"),
                })
                continue
            if _classify_page_role(p.get("url", "")) == "auth":
                continue  # exclude auth pages entirely from scoring
            if p.get("render_fallback"):
                pages_rendered_fallback += 1

            f = p["features"]
            skip_dimensions = set()
            if p.get("technical_source") == "none":
                skip_dimensions.add("technical_accessibility")
            scored = score_page(f, skip_dimensions=skip_dimensions)
            metrics = compute_page_metrics(f, scored, p)
            page_metrics.append(metrics)
            classification = _classify_page(f)
            entry = {
                "url": p["url"],
                "status_code": p["status_code"],
                "title": f.get("title", ""),
                "word_count": f["word_count"],
                "status_code_http": f.get("status_code", p["status_code"]),
                "canonical": f.get("canonical", ""),
                "robots_meta": f.get("robots_meta", ""),
                "redirect_hops": len(f.get("redirect_chain") or []),
                "schema_valid": f.get("schema_valid", True),
                "schema_types": f.get("schema_types", []),
                "metrics": metrics,
                "categories": scored["categories"],
                "dimensions": scored["dimensions"],
                "score": scored["score"],
                "content_depth_score": scored.get("content_depth_score"),
                "recommendations": scored["recommendations"],
                # Phase 3 page-type classification (additive)
                "page_type": classification.get("page_type"),
                "page_confidence": classification.get("confidence"),
                "scored_dimensions": scored.get("scored_dimensions"),
                "missing_dimensions": scored.get("missing_dimensions"),
                "score_partial": scored.get("score_partial"),
                "gated_signals": scored.get("gated_signals") or [],
                # Phase 1 raw/rendered provenance (nested to avoid duplication)
                "provenance": {
                    "raw_word_count": p.get("raw_word_count"),
                    "rendered_word_count": p.get("rendered_word_count"),
                    "words_without_js": p.get("raw_word_count"),
                    "raw_status": p.get("raw_status"),
                    "rendered_status": p.get("rendered_status"),
                    "raw_final_url": p.get("raw_final_url"),
                    "rendered_final_url": p.get("rendered_final_url"),
                    "raw_redirect_chain": p.get("raw_redirect_chain"),
                    "rendered_redirect_chain": p.get("rendered_redirect_chain"),
                    "raw_content_type": p.get("raw_content_type"),
                    "rendered_content_type": p.get("rendered_content_type"),
                    "render_fallback": p.get("render_fallback"),
                    "render_error": p.get("render_error"),
                    "status_mismatch": p.get("status_mismatch"),
                    "content_source": p.get("content_source"),
                    "technical_source": p.get("technical_source"),
                    "raw_non_html": p.get("raw_non_html"),
                    "non_html_render": p.get("non_html_render"),
                },
            }
            if scored.get("score_partial"):
                entry["scoring_skipped_reason"] = "technical_accessibility skipped: raw HTML not 2xx HTML"
            scored_pages.append(entry)

        # Phase 4: content duplicate detection (exact + near-duplicate groups).
        # Repeated titles: group pages by title and report any group larger than one.
        title_groups: dict[str, list[str]] = {}
        for p in scored_pages:
            t = (p.get("title") or "").strip()
            if t:
                title_groups.setdefault(t, []).append(p.get("url"))
        repeated_titles = [
            {"title": t, "urls": urls}
            for t, urls in title_groups.items()
            if len(urls) > 1
        ]
        dup_groups = _detect_content_duplicates(pages)
        dup_by_url = {
            p["url"]: {
                "content_hash": p.get("content_hash"),
                "is_duplicate": p.get("is_duplicate"),
                "duplicate_of": p.get("duplicate_of"),
                "duplicate_group_id": p.get("duplicate_group_id"),
            }
            for p in pages
            if p.get("features")
        }
        for entry in scored_pages:
            entry.update(dup_by_url.get(entry["url"], {}))

        content_dims = list(WEIGHTS.keys())
        content_depth_vals = [sp["dimensions"].get("content_depth") for sp in scored_pages if sp["dimensions"].get("content_depth") is not None]
        if content_depth_vals:
            content_dims = content_dims + ["content_depth"]
        weights_for_score = {**WEIGHTS, "content_depth": CONTENT_WEIGHT}
        avg = {d: None for d in content_dims}
        for d in content_dims:
            vals = [sp["dimensions"][d] for sp in scored_pages if sp["dimensions"].get(d) is not None]
            avg[d] = round(sum(vals) / len(vals), 1) if vals else None
        score_dimensions_map = {d: avg[d] for d in content_dims if avg[d] is not None}
        site_score = None
        scored_dims_list = [d for d in content_dims if avg[d] is not None]
        if scored_dims_list:
            total_w = sum(weights_for_score[d] for d in scored_dims_list)
            site_score = round(sum(float(avg[d]) * weights_for_score[d] for d in scored_dims_list) / total_w, 1)

        parsed = urlparse(start_url)
        root = f"{parsed.scheme}://{parsed.netloc}"
        llms = await asyncio.to_thread(check_llms_txt, root)
        crawler_access = await asyncio.to_thread(check_ai_crawler_access, root)
        platform_readiness = await asyncio.to_thread(check_ai_platform_readiness, start_url, pages)

        external_results: list[dict[str, Any]] = []
        platforms = self._external_platforms()
        if platforms:
            external_results = await run_external_checks(start_url, pages, platforms, self.external_timeout, self.external_max_concurrency, self.external_max_urls)
        site_metrics = compute_site_metrics(scored_pages, page_metrics, external_results, pages_discovered=len(pages))
        site_metrics.setdefault("coverage", {})
        site_metrics["coverage"]["pages_failed"] = pages_failed
        site_metrics["coverage"]["pages_rendered_fallback"] = pages_rendered_fallback

        result = {
            "start_url": start_url,
            "status": "completed",
            "score": site_score,
            "score_note": "Heuristic prioritization based on the GEO skill. Not a predicted citation rate.",
            "score_dimensions": score_dimensions_map,
            "score_weights": {**WEIGHTS, **({"content_depth": CONTENT_WEIGHT} if content_depth_vals else {})},
            "coverage": {
                "pages_discovered": len(pages),
                "pages_analyzed": len(scored_pages),
                "pages_failed": pages_failed,
                "pages_rendered_fallback": pages_rendered_fallback,
            },
            "pages": scored_pages + skipped_pages,
            "skipped_pages": skipped_pages,
            # Phase 4: content duplicate detection (exact + near-duplicate groups).
            "near_duplicate_groups": dup_groups,
            "repeated_titles": repeated_titles,
            "metrics": site_metrics,
            "llms_txt": llms,
            "ai_crawler_access": crawler_access,
            "ai_platform_readiness": platform_readiness,
            "external_platforms": external_results,
            # "external_checks_enabled": bool(platforms),
        }
        result["summary"] = compute_summary(result)
        result["report_markdown"] = generate_report(result)
        if on_event:
            on_event("audit_completed", {"score": site_score})
        return result

    def run_audit(self, start_url: str, on_event=None) -> dict[str, Any]:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.run_audit_async(start_url, on_event=on_event))
        raise RuntimeError(
            "run_audit() cannot be called from a running event loop. "
            "Use await GeoCheckService(...).run_audit_async(start_url) instead."
        )


# Sync wrapper for callers (e.g. claude_seo_audit.service) that expect a sync renderer.
def _render_with_playwright(url: str) -> str | None:
    try:
        result = asyncio.run(_render_page_async(url))
    except RuntimeError:
        loop = asyncio.new_event_loop()
        try:
            result = loop.run_until_complete(_render_page_async(url))
        finally:
            loop.close()
    if isinstance(result, dict):
        return result.get("html")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Standalone GEO audit service")
    parser.add_argument("url")
    parser.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--output", help="Write GEO-ANALYSIS.md to this path")
    parser.add_argument("--concurrency", type=int, default=5)
    parser.add_argument("--browser-concurrency", type=int, default=5)
    parser.add_argument("--http-concurrency", type=int, default=5)
    parser.add_argument("--external-checks", default="", help="Comma-separated external platforms: youtube,wikipedia,pagespeed,reddit,linkedin")
    parser.add_argument("--external-timeout", type=float, default=None)
    parser.add_argument("--external-max-concurrency", type=int, default=None)
    parser.add_argument("--external-max-urls", type=int, default=None)
    args = parser.parse_args()
    selected = [p.strip().lower() for p in args.external_checks.split(",") if p.strip()]
    svc = GeoCheckService(max_pages=args.max_pages, concurrency=args.concurrency, browser_concurrency=args.browser_concurrency, http_concurrency=args.http_concurrency, external_checks=selected or None, external_timeout=args.external_timeout, external_max_concurrency=args.external_max_concurrency, external_max_urls=args.external_max_urls)
    result = svc.run_audit(args.url)
    body = json.dumps(result, indent=2) if args.json else result["report_markdown"]
    if args.output:
        Path(args.output).write_text(body, encoding="utf-8")
        print(f"Report written to {args.output}")
    else:
        print(body)


if __name__ == "__main__":
    main()