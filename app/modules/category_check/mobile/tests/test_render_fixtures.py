"""
Rendered-page fixture tests served over localhost via stdlib http.server
(no internet, no extra deps). Uses Playwright Chromium to exercise the
render collector end-to-end.

Fixtures: horizontal overflow, tiny tap targets with/without spacing,
inline-in-sentence links, small text, JS-injected viewport, intrusive overlay.
"""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.modules.category_check.mobile.collectors.render import (
    MobileBrowserPool,
    RenderCollector,
)
from app.modules.category_check.mobile.config import MobileConfig
from app.modules.category_check.mobile.models import CollectedData, RawFetch

HTML_BY_PATH = {
    "/overflow": "<html><head><meta name='viewport' content='width=device-width, initial-scale=1'></head>"
    "<body><div style='width:500px'>wide div</div></body></html>",
    "/targets": "<html><head><meta name='viewport' content='width=device-width, initial-scale=1'></head>"
    "<body>"
    "<a href='/' style='display:inline-block;width:16px;height:16px'>x</a>"
    "<a href='/' style='display:inline-block;width:48px;height:48px;margin:20px'>y</a>"
    "</body></html>",
    "/inline": "<html><head><meta name='viewport' content='width=device-width, initial-scale=1'></head>"
    "<body><p>This is a sentence with an <a href='/'>inline link</a> in the middle of text.</p></body></html>",
    "/small": "<html><head><meta name='viewport' content='width=device-width, initial-scale=1'></head>"
    "<body><p style='font-size:10px'>This is small text content for testing font legibility threshold here.</p></body></html>",
    "/jsvp": "<html><head></head>"
    "<body><script>document.write('<meta name=\"viewport\" content=\"width=device-width\">');</script></body></html>",
    "/overlay": "<html><head><meta name='viewport' content='width=device-width, initial-scale=1'></head>"
    "<body><div style='position:fixed;top:0;left:0;width:100%;height:100%;background:red'></div>"
    "<p>content</p></body></html>",
}


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = HTML_BY_PATH.get(self.path, "<html></html>").encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _start_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    return server, port


async def _render(url_path, port):
    # Each test runs in its own asyncio loop; reset the singleton pool so the
    # browser is launched in the current loop (a cross-loop browser channel is dead).
    MobileBrowserPool.reset_instance()
    cfg = MobileConfig()
    render = RenderCollector(cfg)
    data = CollectedData(
        url=f"http://127.0.0.1:{port}{url_path}",
        page_id="p",
        audit_id="audit",
        desktop=RawFetch(url=f"http://127.0.0.1:{port}{url_path}", ua="desktop", evaluated=True),
        mobile=RawFetch(url=f"http://127.0.0.1:{port}{url_path}", ua="smartphone", evaluated=True),
    )
    rendered = await render.render_page(f"http://127.0.0.1:{port}{url_path}", data)
    return rendered


@pytest.mark.asyncio
async def test_render_overflow():
    server, port = _start_server()
    try:
        rendered = await _render("/overflow", port)
        assert rendered.evaluated is True
        assert rendered.scroll_width > rendered.device_width
        assert len(rendered.overflowing) >= 1
    finally:
        server.shutdown()


@pytest.mark.asyncio
async def test_render_tiny_targets():
    server, port = _start_server()
    try:
        rendered = await _render("/targets", port)
        assert rendered.evaluated is True
        assert any(t["undersized"] for t in rendered.tap_targets)
    finally:
        server.shutdown()


@pytest.mark.asyncio
async def test_render_inline_link_exception():
    server, port = _start_server()
    try:
        rendered = await _render("/inline", port)
        assert rendered.evaluated is True
        inline_links = [t for t in rendered.tap_targets if t["inline_in_sentence"]]
        assert len(inline_links) >= 1
    finally:
        server.shutdown()


@pytest.mark.asyncio
async def test_render_small_text():
    server, port = _start_server()
    try:
        rendered = await _render("/small", port)
        assert rendered.evaluated is True
        assert any(t["font_size_px"] < 12 for t in rendered.text_nodes)
    finally:
        server.shutdown()


@pytest.mark.asyncio
async def test_render_js_injected_viewport():
    server, port = _start_server()
    try:
        rendered = await _render("/jsvp", port)
        assert rendered.evaluated is True
        assert "width=device-width" in rendered.viewport_meta_raw
    finally:
        server.shutdown()


@pytest.mark.asyncio
async def test_render_overlay():
    server, port = _start_server()
    try:
        rendered = await _render("/overlay", port)
        assert rendered.evaluated is True
        assert any(o["viewport_share"] > 0.5 for o in rendered.overlays)
    finally:
        server.shutdown()
