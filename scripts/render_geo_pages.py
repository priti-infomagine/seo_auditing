#!/usr/bin/env python3
"""One-off helper: save Playwright-rendered HTML for the four GEO fixtures.

This script intentionally uses the network. It is not a pytest test; pytest tests
must remain offline and use mocks/HTML fixtures.

Usage:
    python scripts/render_geo_pages.py --urls urls.json
    python scripts/render_geo_pages.py --urls '{"home": "https://...", ...}'

The JSON maps the four page names (home, city, policy, login) to absolute URLs.
Successful renders are written next to the raw fixtures as
``<name>.rendered.html``; error-like renders are written as
``<name>.error.rendered.html`` and the manifest records why. Raw ``*.html``
fixtures are never overwritten.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "geo"
PAGES = {
    "home": "home.raw.html",
    "city": "city.raw.html",
    "policy": "policy.raw.html",
    "login": "login.raw.html",
}
ERROR_MARKERS = re.compile(
    r"(?i)(\b(?:404|not found|access denied|forbidden|captcha|"
    r"just a moment|enable javascript and cookies|please verify you are human)\b)"
)
MIN_RENDERED_CHARS = 300


async def load_urls(raw: str) -> dict[str, str]:
    path = Path(raw)
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
    else:
        data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("--urls must be a JSON object mapping page names to URLs")
    missing = [name for name in PAGES if name not in data or not str(data[name]).strip()]
    if missing:
        raise ValueError(f"missing URL(s) for: {', '.join(missing)}")
    return {name: str(data[name]) for name in PAGES}


async def looks_like_error(
    status: int | None,
    title: str,
    text: str,
    has_form: bool = False,
) -> str | None:
    if status is not None and status >= 400:
        return f"HTTP {status}"
    if ERROR_MARKERS.search(f"{title}\n{text}"):
        return "error/captcha/challenge marker in title or body"
    compact = re.sub(r"\s+", "", text)
    # Short multi-step sign-in/up flows can be mostly form controls; do not flag
    # those just because the visible prose is small.
    if len(compact) < MIN_RENDERED_CHARS and not has_form:
        return f"rendered body too small ({len(compact)} chars)"
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--urls",
        required=True,
        help="JSON object/path mapping home|city|policy|login to absolute URLs",
    )
    parser.add_argument(
        "--out-dir",
        default=str(FIXTURE_DIR),
        help="directory for rendered outputs (default: tests/fixtures/geo)",
    )
    args = parser.parse_args()

    try:
        urls = load_urls(args.urls)
    except Exception as exc:  # noqa: BLE001
        print(f"invalid --urls: {exc}", file=sys.stderr)
        return 2

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is not installed; install it before running this one-off script.", file=sys.stderr)
        return 2

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "generated_by": "scripts/render_geo_pages.py",
        "pages": {},
        "all_ok": True,
    }

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 800},
        )
        page = context.new_page()
        try:
            for name, filename in PAGES.items():
                url = urls[name]
                entry: dict[str, Any] = {"url": url, "raw_file": filename}
                try:
                    response = page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                    try:
                        page.wait_for_load_state("networkidle", timeout=15_000)
                    except Exception:  # noqa: BLE001
                        entry["error"] = "networkidle timeout"
                        raise
                    status = response.status if response is not None else None
                    content_type = response.headers.get("content-type", "") if response is not None else ""
                    title = page.title()
                    text = page.inner_text("body")
                    has_form = page.locator("input, textarea, select, button").count() > 0
                    error = looks_like_error(status, title, text, has_form)
                    entry.update(
                        {
                            "status": status,
                            "final_url": page.url,
                            "content_type": content_type,
                            "title": title,
                            "text_chars": len(re.sub(r"\s+", "", text)),
                            "word_count": len(text.split()),
                            "has_form": has_form,
                            "ok": error is None,
                        }
                    )
                    if error:
                        entry["error"] = error
                        manifest["all_ok"] = False
                        out = out_dir / f"{Path(filename).stem}.error.rendered.html"
                    else:
                        out = out_dir / f"{Path(filename).stem}.rendered.html"
                    out.write_text(page.content(), encoding="utf-8")
                    entry["output"] = str(out)
                except Exception as exc:  # noqa: BLE001
                    manifest["all_ok"] = False
                    entry["error"] = f"{type(exc).__name__}: {exc}"
                    entry["ok"] = False
                manifest["pages"][name] = entry
                print(
                    f"{name}: status={entry.get('status')} ok={entry.get('ok')} "
                    f"output={entry.get('output', '-')}"
                    + (f" error={entry.get('error')}" if entry.get("error") else "")
                )
        finally:
            context.close()
            browser.close()

    manifest_path = out_dir / "render_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"manifest: {manifest_path}")
    return 0 if manifest["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
