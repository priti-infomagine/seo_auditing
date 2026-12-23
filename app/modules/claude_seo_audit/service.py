"""
Full website audit service that wraps claude-seo scripts.

No vendor code is modified.  The claude-seo scripts are imported by adding
their directory to sys.path and calling their public functions / CLI.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# Make vendor/claude-seo/scripts importable WITHOUT touching vendor code.
# ---------------------------------------------------------------------------
SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "vendor" / "claude-seo" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

# Import the geo standalone service's Playwright renderer (no vendor dependency)
from app.modules.category_check.geo.geo_check_service import _render_with_playwright


def render_page(url, mode="always", viewport="desktop", timeout_ms=30000,
                extract_content=False, extract_accessibility=False):
    html = _render_with_playwright(url)
    if not html:
        return {"error": "playwright render failed", "status_code": None, "content": None,
                "url": url, "render_engine": None, "mode_used": "raw", "is_spa": None}
    return {"error": None, "status_code": 200, "content": html, "raw_content": html,
            "url": url, "render_engine": "playwright", "mode_used": "always", "is_spa": None}


def _run_script(script_name: str, *args: str) -> dict:
    """Call a claude-seo script via subprocess with --json output."""
    cmd = [sys.executable, str(SCRIPTS_DIR / script_name), *args, "--json"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"{script_name} failed (exit {proc.returncode}):\n{proc.stderr}")
    if not proc.stdout.strip():
        raise RuntimeError(f"{script_name} returned empty output. stderr:\n{proc.stderr}")
    return json.loads(proc.stdout)


def _audit_single_page(url: str, render_mode: str, timeout_ms: int) -> Dict[str, Any]:
    """
    Render one URL with Chromium, then run parse_html + page_checks + agentic_check
    against the rendered DOM. Returns a dict ready for the API response.
    """
    result: Dict[str, Any] = {
        "url": url,
        "status_code": None,
        "render_engine": None,
        "render_ms": None,
        "mode_used": "raw",
        "is_spa": None,
        "title": None,
        "technical_checks": {},
        "agentic_checks": {},
        "error": None,
    }

    try:
        # Step 1: Render via Chromium (Playwright). mode="always" forces a browser.
        start = time.monotonic()
        rendered = render_page(
            url,
            mode=render_mode,
            viewport="desktop",
            timeout_ms=timeout_ms,
            extract_content=False,
            extract_accessibility=False,
        )
        elapsed_ms = (time.monotonic() - start) * 1000.0

        if rendered["error"]:
            result["error"] = rendered["error"]
            # Still try agentic check (robots/llms.txt) which doesn't need JS
            try:
                result["agentic_checks"] = _run_script("agentic_check.py", url)
            except Exception as e:
                result["agentic_checks"] = {"error": str(e)}
            return result

        result["status_code"] = rendered["status_code"]
        result["render_engine"] = rendered.get("render_engine")
        result["render_ms"] = round(elapsed_ms, 1)
        result["mode_used"] = rendered.get("mode_used", "raw")
        result["is_spa"] = rendered.get("is_spa")

        html = rendered["content"] or rendered["raw_content"] or ""
        final_url = rendered["url"]

        if not html:
            result["error"] = "No HTML content after render"
            return result

        # Step 2: Save rendered HTML to a temp file for the file-based scripts
        with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False, encoding="utf-8") as f:
            f.write(html)
            tmp_path = f.name

        try:
            # Step 3: parse_html.py on rendered DOM (file is a positional arg, not --file)
            page_data = _run_script("parse_html.py", tmp_path, "--json")
            result["title"] = page_data.get("title")

            # Step 4: page_checks.py on rendered DOM (49 on-page checks)
            result["technical_checks"] = _run_script(
                "page_checks.py", "--file", tmp_path, "--base-url", final_url
            )
        finally:
            os.unlink(tmp_path)

        # Step 5: agentic_check.py (robots.txt, /llms.txt, etc. — no JS needed)
        try:
            result["agentic_checks"] = _run_script("agentic_check.py", url)
        except Exception as e:
            result["agentic_checks"] = {"error": str(e)}

    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"

    return result


def _discover_internal_links(url: str, limit: int) -> List[str]:
    """Best-effort discovery of internal links from raw HTML (cheap, no render)."""
    try:
        from fetch_page import fetch_page  # noqa: E402
    except Exception:
        return []

    fetched = fetch_page(url)
    if not fetched.get("content"):
        return []

    base = str(url)
    base_netloc = urlparse(base).netloc
    internal: List[str] = []
    soup = BeautifulSoup(fetched["content"], "html.parser")
    for a in soup.find_all("a", href=True):
        href = a["href"]
        full = urljoin(base, href)
        if urlparse(full).netloc == base_netloc:
            if full not in internal:
                internal.append(full)
        if len(internal) >= limit:
            break
    return internal


def run_full_audit(
    url: str,
    max_pages: int = 10,
    render_mode: str = "always",
    timeout_ms: int = 30000,
) -> Dict[str, Any]:
    """
    Run a full website audit using claude-seo scripts.

    Renders the homepage via Chromium, applies all SEO checks, then discovers
    internal links and audits additional pages up to max_pages.
    """
    start_total = time.monotonic()

    # Render the homepage first
    homepage = _audit_single_page(str(url), render_mode, timeout_ms)
    results: List[Dict[str, Any]] = [homepage]

    # Discover and audit additional internal pages
    if max_pages > 1 and not homepage.get("error"):
        internal_links = _discover_internal_links(str(url), limit=max_pages - 1)
        for link_url in internal_links:
            results.append(_audit_single_page(link_url, render_mode, timeout_ms))

    total_seconds = round(time.monotonic() - start_total, 1)

    return {
        "target_url": str(url),
        "pages_audited": len(results),
        "total_time_seconds": total_seconds,
        "results": results,
    }
