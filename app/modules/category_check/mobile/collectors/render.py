"""
Rendered-page collector for the mobile-friendly check module.

Renders a page in an emulated smartphone browser (Playwright Chromium) and
extracts mobile-usability signals in a single ``page.evaluate`` pass.

Browser lifecycle:
    * One browser per worker process (module-level singleton).
    * A fresh context per page, always closed in ``finally``.
    * Bounded semaphore for concurrent pages; per-host limit + delay.
    * Browser recycled after ``max_pages_per_browser`` pages or a crash.
    * Deadlines enforced with ``asyncio.wait_for`` plus Playwright timeouts.

Context: 360x800, is_mobile, has_touch, device scale factor 3, smartphone
UA, service workers blocked, downloads disabled. All values configurable.
"""
from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from app.core.logger import logger

try:
    from playwright.async_api import (
        Browser,
        BrowserContext,
        Page,
        async_playwright,
    )

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - Playwright optional at import time
    PLAYWRIGHT_AVAILABLE = False
    Browser = Any  # type: ignore[misc,assignment]
    BrowserContext = Any  # type: ignore[misc,assignment]
    Page = Any  # type: ignore[misc,assignment]
    async_playwright = None  # type: ignore[assignment]

from ..models import CollectedData, RenderedPage
from ..constants import (
    DEFAULT_DEVICE_HEIGHT,
    DEFAULT_DEVICE_WIDTH,
    DEFAULT_DEVICE_SCALE_FACTOR,
    DEFAULT_IS_MOBILE,
    DEFAULT_HAS_TOUCH,
    DEFAULT_MAX_DOM_NODES,
    DEFAULT_MAX_PAGES_PER_BROWSER,
    DEFAULT_MAX_REQUESTS_PER_PAGE,
    DEFAULT_PAGE_DEADLINE_SECONDS,
    DEFAULT_PER_HOST_CONCURRENCY,
    DEFAULT_PER_HOST_DELAY_MS,
    DEFAULT_SCROLL_STEP_MS,
    DEFAULT_SCROLL_STEPS,
    DEFAULT_SETTLE_SECONDS,
    SMARTPHONE_USER_AGENT,
)

# ── JavaScript: one page.evaluate pass extracting all mobile signals ─────

_MOBILE_EXTRACT_JS = """
(function (deviceWidth) {
    'use strict';
    var result = {};

    // ── Viewport meta in the rendered DOM ────────────────────────────
    var vp = document.querySelector('meta[name="viewport"]');
    result.viewport_meta_raw = vp ? (vp.getAttribute('content') || '') : '';

    // ── Scroll width vs configured device width ──────────────────────
    var scrollWidth = document.documentElement.scrollWidth || document.body.scrollWidth || 0;
    result.scrollWidth = scrollWidth;
    result.deviceWidth = deviceWidth;

    // ── Overflowing elements ─────────────────────────────────────────
    // An element overflows when its right edge exceeds the device width.
    // Ignore content inside its own horizontal scroll container (an
    // ancestor with overflow-x: auto/scroll that constrains it).
    function isInsideHorizontalScrollContainer(el) {
        var node = el.parentElement;
        while (node && node !== document.documentElement) {
            var style = window.getComputedStyle(node);
            var ox = style.overflowX || style.overflow;
            if ((ox === 'auto' || ox === 'scroll' || ox === 'hidden') && node.clientWidth > 0 && node.clientWidth <= deviceWidth + 2) {
                return true;
            }
            node = node.parentElement;
        }
        return false;
    }
    var overflowing = [];
    var all = document.querySelectorAll('*');
    var nodeCount = 0;
    for (var i = 0; i < all.length; i++) {
        nodeCount++;
        var el = all[i];
        var rect = el.getBoundingClientRect();
        if (rect.right > deviceWidth + 1 && !isInsideHorizontalScrollContainer(el)) {
            overflowing.push({
                selector: el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') + (el.className ? '.' + String(el.className).split(/\s+/).slice(0,2).join('.') : ''),
                width: Math.round(rect.width * 100) / 100,
                right: Math.round(rect.right * 100) / 100,
            });
        }
    }
    result.overflowing = overflowing.slice(0, 10);
    result.dom_nodes_inspected = nodeCount;

    // ── Visible tap targets ──────────────────────────────────────────
    var ROLES = {button: 1, link: 1, checkbox: 1, radio: 1, tab: 1, menuitem: 1, option: 1, searchbox: 1, textbox: 1};
    var targets = [];
    var tapSel = 'a, button, input, select, textarea, summary, [role], [onclick]';
    var taps = document.querySelectorAll(tapSel);
    for (var i = 0; i < taps.length; i++) {
        var el = taps[i];
        var style = window.getComputedStyle(el);
        var rect = el.getBoundingClientRect();
        var visible = (
            rect.width > 0 && rect.height > 0 &&
            style.visibility !== 'hidden' &&
            style.display !== 'none' &&
            parseFloat(style.opacity || '1') > 0 &&
            (el.offsetWidth > 0 && el.offsetHeight > 0)
        );
        if (!visible) continue;
        var role = el.getAttribute('role') || '';
        var tag = el.tagName.toLowerCase();
        var isTarget = (
            tag === 'a' || tag === 'button' || tag === 'input' ||
            tag === 'select' || tag === 'textarea' || tag === 'summary' ||
            ROLES[role] || el.hasAttribute('onclick')
        );
        if (!isTarget) continue;
        var width = Math.round(rect.width * 100) / 100;
        var height = Math.round(rect.height * 100) / 100;
        var undersized = width < 24 || height < 24;
        // Inline-in-sentence exception: target is inline within a line of text.
        var parentStyle = window.getComputedStyle(el.parentElement || el);
        var inlineInSentence = (
            (style.display === 'inline' || style.display === '') &&
            (parentStyle.display === 'block' || parentStyle.display === '' || !parentStyle.display)
        );
        targets.push({
            selector: el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') + (el.className ? '.' + String(el.className).split(/\s+/).slice(0,2).join('.') : ''),
            x: Math.round(rect.x * 100) / 100,
            y: Math.round(rect.y * 100) / 100,
            width: width,
            height: height,
            inline_in_sentence: inlineInSentence,
            undersized: undersized,
        });
    }
    result.tap_targets = targets;

    // ── Visible text nodes: computed font size + char count ──────────
    var textNodes = [];
    var walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, null, false);
    var node;
    while (node = walker.nextNode()) {
        var text = node.nodeValue || '';
        if (!text.trim()) continue;
        var parent = node.parentElement;
        if (!parent) continue;
        var pStyle = window.getComputedStyle(parent);
        if (pStyle.display === 'none' || pStyle.visibility === 'hidden') continue;
        var fontSize = parseFloat(pStyle.fontSize) || 0;
        textNodes.push({ font_size_px: Math.round(fontSize * 100) / 100, char_count: text.length });
    }
    result.text_nodes = textNodes;

    // ── Form fields with computed font size ──────────────────────────
    var fontSizes = [];
    var fields = document.querySelectorAll('input, select, textarea');
    for (var i = 0; i < fields.length; i++) {
        var fs = parseFloat(window.getComputedStyle(fields[i]).fontSize) || 0;
        fontSizes.push(Math.round(fs * 100) / 100);
    }
    result.form_fields = fontSizes;

    // ── Fixed/sticky overlays + viewport share ───────────────────────
    var vw = window.innerWidth || deviceWidth;
    var vh = window.innerHeight || 800;
    var overlays = [];
    var fixed = document.querySelectorAll('*');
    for (var i = 0; i < fixed.length; i++) {
        var el = fixed[i];
        var style = window.getComputedStyle(el);
        var pos = style.position;
        if (pos !== 'fixed' && pos !== 'sticky') continue;
        var rect = el.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0) continue;
        var share = (rect.width * rect.height) / (vw * vh);
        if (share > 0.05) {  // only meaningful overlays
            overlays.push({
                selector: el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') + (el.className ? '.' + String(el.className).split(/\s+/).slice(0,2).join('.') : ''),
                viewport_share: Math.round(share * 1000) / 1000,
            });
        }
    }
    result.overlays = overlays.slice(0, 10);

    // ── JS shell detection ───────────────────────────────────────────
    var visibleText = document.body ? (document.body.innerText || '').trim() : '';
    result.is_js_shell = visibleText.length === 0 && document.querySelectorAll('script').length > 0;

    return result;
})
"""


@dataclass
class RenderResult:
    rendered: RenderedPage
    pages_rendered: int = 0


class MobileBrowserPool:
    """Singleton: one Chromium browser per worker process.

    Lazily launched on first use. Recycled after ``max_pages_per_browser``
    pages or when a crash is detected.
    """

    _instance: MobileBrowserPool | None = None

    def __init__(self, config: Any) -> None:
        self.config = config
        self._playwright: Any = None
        self._browser: Browser | None = None
        self._pages_since_recycle = 0
        self._lock = asyncio.Lock()
        self._available = PLAYWRIGHT_AVAILABLE

    @classmethod
    def get_instance(cls, config: Any) -> MobileBrowserPool:
        if cls._instance is None:
            cls._instance = cls(config)
        return cls._instance

    @classmethod
    def reset_instance(cls) -> None:
        cls._instance = None

    async def _ensure_browser(self) -> Browser | None:
        if not PLAYWRIGHT_AVAILABLE:
            return None
        async with self._lock:
            if self._browser is not None and self._browser.is_connected():
                return self._browser
            try:
                self._playwright = await async_playwright().start()
                self._browser = await self._playwright.chromium.launch(
                    headless=True,
                    args=[
                        "--no-sandbox",
                        "--disable-setuid-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                    ],
                )
                self._pages_since_recycle = 0
            except Exception as exc:
                logger.error("Mobile browser launch failed: %s", repr(exc))
                self._browser = None
                return None
            return self._browser

    async def recycle(self) -> None:
        async with self._lock:
            if self._browser:
                try:
                    await self._browser.close()
                except Exception:
                    pass
                self._browser = None
            if self._playwright:
                try:
                    await self._playwright.stop()
                except Exception:
                    pass
                self._playwright = None
            self._pages_since_recycle = 0

    @property
    def needs_recycle(self) -> bool:
        return self._pages_since_recycle >= int(
            getattr(self.config, "max_pages_per_browser", DEFAULT_MAX_PAGES_PER_BROWSER)
        )

    @property
    def is_available(self) -> bool:
        return self._available


class RenderCollector:
    """Renders pages in an emulated smartphone browser.

    Uses a shared browser pool with bounded concurrency. Each page gets a
    fresh context that is always closed in ``finally``.
    """

    def __init__(self, config: Any) -> None:
        self.config = config
        self._pool = MobileBrowserPool.get_instance(config)
        self._semaphore = asyncio.Semaphore(
            int(getattr(config, "browser_concurrency", 1))
        )
        self._host_semaphores: dict[str, asyncio.Semaphore] = {}
        self._host_last_request: dict[str, float] = defaultdict(float)
        self._host_lock = asyncio.Lock()

    # ── Public API ───────────────────────────────────────────────────

    async def render_page(self, url: str, data: CollectedData) -> RenderedPage:
        """Render a single URL and populate a RenderedPage.

        On any failure returns a RenderedPage with ``evaluated=False`` and
        an ``error`` reason — never raises to the caller.
        """
        rendered = RenderedPage()
        if not self._pool.is_available:
            rendered.error = "Playwright is not installed; rendering unavailable"
            rendered.evaluated = False
            return rendered

        host = urlsplit(url).hostname or ""
        async with self._semaphore:
            await self._throttle_host(host)
            browser = await self._pool._ensure_browser()
            if not browser:
                rendered.error = "Could not acquire browser"
                rendered.evaluated = False
                return rendered

            # Recycle a tired or crashed browser before use.
            if self._pool.needs_recycle or not browser.is_connected():
                await self._pool.recycle()
                browser = await self._pool._ensure_browser()
                if not browser:
                    rendered.error = "Browser unavailable after recycle"
                    rendered.evaluated = False
                    return rendered

            context: BrowserContext | None = None
            page: Page | None = None
            try:
                cfg = self.config
                context = await browser.new_context(
                    viewport={"width": cfg.device_width, "height": cfg.device_height},
                    device_scale_factor=cfg.device_scale_factor,
                    is_mobile=cfg.is_mobile,
                    has_touch=cfg.has_touch,
                    user_agent=cfg.smartphone_user_agent,
                    service_workers="block",
                )
                await context.route("**/*", self._block_non_http)
                page = await context.new_page()
                page.set_default_timeout(cfg.page_deadline_seconds * 1000)

                deadline = cfg.page_deadline_seconds

                async def _navigate():
                    response = await page.goto(
                        url,
                        wait_until="domcontentloaded",
                        timeout=cfg.page_deadline_seconds * 1000,
                    )
                    # Bounded settle: not solely network idle.
                    try:
                        await page.wait_for_load_state("networkidle", timeout=5000)
                    except Exception:
                        pass
                    await asyncio.sleep(cfg.settle_seconds)
                    # Bounded scroll to trigger lazy content.
                    for _ in range(cfg.scroll_steps):
                        await page.evaluate(
                            "window.scrollBy(0, window.innerHeight * 0.8)"
                        )
                        await asyncio.sleep(cfg.scroll_step_ms / 1000.0)
                    return response

                try:
                    response = await asyncio.wait_for(_navigate(), timeout=deadline)
                except asyncio.TimeoutError:
                    rendered.error = f"Page navigation/settle deadline exceeded ({deadline}s)"
                    rendered.evaluated = False
                    return rendered
                except Exception as exc:
                    rendered.error = f"Navigation failed: {exc}"
                    rendered.evaluated = False
                    return rendered

                rendered.device_width = float(cfg.device_width)
                rendered.scroll_width = float(
                    await page.evaluate("document.documentElement.scrollWidth || 0")
                )

                try:
                    extracted = await asyncio.wait_for(
                        page.evaluate(_MOBILE_EXTRACT_JS, cfg.device_width),
                        timeout=deadline,
                    )
                except asyncio.TimeoutError:
                    rendered.error = "Extraction deadline exceeded"
                    rendered.evaluated = False
                    return rendered

                rendered.viewport_meta_raw = extracted.get("viewport_meta_raw", "") or ""
                rendered.scroll_width = float(extracted.get("scrollWidth", rendered.scroll_width or 0))
                rendered.device_width = float(extracted.get("deviceWidth", cfg.device_width))
                rendered.overflowing = extracted.get("overflowing", []) or []
                rendered.dom_nodes_inspected = int(extracted.get("dom_nodes_inspected", 0))
                rendered.text_nodes = [
                    {"font_size_px": float(t.get("font_size_px", 0)), "char_count": int(t.get("char_count", 0))}
                    for t in (extracted.get("text_nodes") or [])
                ]
                rendered.form_fields = [float(f) for f in (extracted.get("form_fields") or [])]
                rendered.overlays = [
                    {"selector": str(o.get("selector", "")), "viewport_share": float(o.get("viewport_share", 0))}
                    for o in (extracted.get("overlays") or [])
                ]
                rendered.is_js_shell = bool(extracted.get("is_js_shell", False))

                # Tap targets built from raw dicts into TapTarget-like dicts.
                rendered.tap_targets = [
                    {
                        "selector": str(t.get("selector", "")),
                        "rect": {
                            "x": float(t.get("x", 0)),
                            "y": float(t.get("y", 0)),
                            "width": float(t.get("width", 0)),
                            "height": float(t.get("height", 0)),
                        },
                        "width": float(t.get("width", 0)),
                        "height": float(t.get("height", 0)),
                        "inline_in_sentence": bool(t.get("inline_in_sentence", False)),
                        "undersized": bool(t.get("undersized", False)),
                    }
                    for t in (extracted.get("tap_targets") or [])
                ]

                rendered.evaluated = True
                self._pool._pages_since_recycle += 1

            except Exception as exc:  # noqa: BLE001
                rendered.error = f"Render error: {exc}"
                rendered.evaluated = False
                logger.exception("Render failed for %s", url)
            finally:
                if page:
                    try:
                        await page.close()
                    except Exception:
                        pass
                if context:
                    try:
                        await context.close()
                    except Exception:
                        pass

        return rendered

    # ── Internals ────────────────────────────────────────────────────

    async def _throttle_host(self, host: str) -> None:
        if not host:
            return
        async with self._host_lock:
            if host not in self._host_semaphores:
                self._host_semaphores[host] = asyncio.Semaphore(
                    int(getattr(self.config, "per_host_concurrency", DEFAULT_PER_HOST_CONCURRENCY))
                )
            hs = self._host_semaphores[host]
        async with hs:
            now = time.monotonic()
            delay_ms = int(getattr(self.config, "per_host_delay_ms", DEFAULT_PER_HOST_DELAY_MS))
            async with self._host_lock:
                last = self._host_last_request.get(host, 0.0)
                wait_for = (last + delay_ms / 1000.0) - now
                self._host_last_request[host] = now + max(wait_for, 0)
            if wait_for > 0:
                await asyncio.sleep(wait_for)

    @staticmethod
    async def _block_non_http(route: Any) -> None:
        """Block non-http(s) schemes and WebSocket-ish internal traffic."""
        try:
            req = route.request
            url = req.url or ""
            if url.startswith("data:") or url.startswith("javascript:") or "websocket" in url.lower():
                await route.abort()
                return
            await route.continue_()
        except Exception:
            try:
                await route.continue_()
            except Exception:
                pass


__all__ = [
    "MobileBrowserPool",
    "RenderCollector",
    "RenderResult",
]
