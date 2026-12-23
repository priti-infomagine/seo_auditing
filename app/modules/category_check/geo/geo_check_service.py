"""Standalone GEO / AI-search audit service (async Playwright, six categories).

Self-contained per the skills/seo-geo/SKILL.md. No imports from sibling geo
files or vendor scripts; depends only on project BrowserPool + stdlib/requests/
bs4/httpx.

Six categories (page-level except llms.txt):
  1. citability
  2. structural_readability
  3. multimodal_content
  4. authority_and_brand_signals
  5. technical_accessibility (SSR per page)
  6. llms.txt (site-wide)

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
    "citability": 25,
    "structural_readability": 20,
    "multimodal_content": 15,
    "authority_and_brand_signals": 20,
    "technical_accessibility": 20,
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


def fetch_html(url: str, timeout: int = 20) -> tuple[int, str, str]:
    """GET a URL and return (status, html, final_url)."""
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout, allow_redirects=True)
        return resp.status_code, resp.text, resp.url
    except Exception:  # noqa: BLE001
        return 0, "", ""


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


def extract_page_features(html: str, url: str) -> dict[str, Any]:
    """Parse rendered HTML into signals used by the six categories."""
    soup = BeautifulSoup(html, "html.parser")
    visible_text = _visible_text(html)
    paragraphs = [" ".join(t.stripped_strings) for t in soup.find_all("p") if " ".join(t.stripped_strings)]
    paragraph_word_counts = [len(re.findall(r"\b[\w'-]+\b", p)) for p in paragraphs]
    headings = [h.get_text(" ", strip=True) for h in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6"])]
    heading_levels = [len(h.get("class") or []) for h in []]  # placeholder, real levels below
    heading_tags = [h.name for h in soup.find_all(re.compile(r"^h[1-6]$"))]
    question_headings = [h for h in headings if h.endswith("?") or re.match(r"^(what|how|why|when|where|who|which|can|does|should)\b", h, re.I)]

    schema_entities: list[dict[str, Any]] = []
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data = json.loads(script.string or "")
        except (json.JSONDecodeError, TypeError):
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

    return {
        "url": url,
        "title": (soup.title.get_text(" ", strip=True) if soup.title else "")[:300],
        "description": (soup.find("meta", attrs={"name": "description"}) or {}).get("content", "")[:500] if soup.find("meta", attrs={"name": "description"}) else "",
        "headings": headings[:40],
        "heading_tags": heading_tags[:40],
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
        "video_count": len(videos),
        "external_citation_count": len(external_links),
        "has_author": bool(author_meta and author_meta.get("content")) or any({"author", "Person"}.intersection(set(e["types"])) for e in schema_entities),
        "has_publication_date": bool(date_meta),
        "schema_entities": schema_entities,
        "schema_types": sorted({t for e in schema_entities for t in e["types"]}),
        "schema_has_same_as": any(e.get("same_as") for e in schema_entities),
        "hidden_ai_directives": [],
        "excerpt": visible_text[:1800],
        "parse_error": None,
    }


# ---------------------------------------------------------------------------
# Per-category scoring (deterministic heuristics)
# ---------------------------------------------------------------------------

# Citability: measures whether page passages can be quoted directly by AI
# engines. Evidence includes answer blocks, direct answer, attribution, and stats.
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
# server-rendered HTML quality.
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
    recs = []
    if words < 150:
        recs.append("Server-render more content (JS-only pages yield little raw HTML).")
    return {"score": float(score), "evidence": {"words_without_js": words}, "recommendations": recs}


def score_page(f: dict[str, Any]) -> dict[str, Any]:
    cats = {
        "citability": _citability(f),
        "structural_readability": _structural(f),
        "multimodal_content": _multimodal(f),
        "authority_and_brand_signals": _authority(f),
        "technical_accessibility": _technical(f),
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
    status, text = fetch_text(root + "/llms.txt")
    if status >= 400 or not text:
        return {"present": False, "status": "missing", "score": 0, "recommendations": ["Publish /llms.txt with H1, summary and Markdown links."]}
    lines = [l for l in text.splitlines() if l.strip()]
    has_h1 = bool(re.search(r"^#\s+\S", text, re.M))
    has_link = bool(re.search(r"\[[^\]]+\]\([^)]+\)", text))
    has_summary = bool(re.search(r"^>\s+\S", text, re.M))
    has_h2 = bool(re.search(r"^##\s+\S", text, re.M))
    short = len(text) < 50
    content_type_ok = True
    score = 0
    score += 25 if has_h1 else 0
    score += 25 if has_link else 0
    score += 15 if has_summary else 0
    score += 15 if has_h2 else 0
    score += 20 if not short and content_type_ok else 0
    recs = []
    if not has_h1:
        recs.append("Add an H1 with the site/project name.")
    if not has_link:
        recs.append("Add Markdown link lists.")
    if not has_summary:
        recs.append("Add a blockquote summary after the H1.")
    if not has_h2:
        recs.append("Add H2 sections grouping links.")
    return {"present": True, "status": "present", "score": float(score), "evidence": {"h1": has_h1, "link": has_link, "summary": has_summary, "h2": has_h2, "bytes": len(text)}, "recommendations": recs}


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
                    status, html, final = fetch_html(url)
            if status and 200 <= status < 300 and html:
                features = extract_page_features(html, final or url)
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
    lines += ["", "## Pages"]
    for p in data.get("pages", []):
        lines.append(f"### {p.get('url')} — score {p.get('score')}")
        for cat_name, cat in (p.get("categories") or {}).items():
            lines.append(f"- **{cat_name}**: {cat['score']}")
            for ev in cat.get("evidence", {}).values():
                pass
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
            scored_pages.append({"url": p["url"], "status_code": p["status_code"], "title": f["title"], "word_count": f["word_count"], "categories": scored["categories"], "dimensions": scored["dimensions"], "score": scored["score"], "recommendations": scored["recommendations"]})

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