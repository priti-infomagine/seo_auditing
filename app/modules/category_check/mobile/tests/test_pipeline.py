"""
Pipeline tests — inline service with mocked collectors (no network, no
browser). Tests idempotent upsert and exactly-once finalisation.
"""
from __future__ import annotations

from app.modules.category_check.mobile.models import (
    RawFetch,
    RenderedPage,
)
from app.modules.category_check.mobile.pipeline import MobileAuditService


class FakeHttp:
    async def fetch_both(self, url):
        html = "<html><head><title>T</title><meta name='viewport' content='width=device-width'></head><body><p>content text here for word count testing</p></body></html>"
        d = RawFetch(url=url, ua="desktop", status_code=200, final_url=url, headers={}, html=html, evaluated=True)
        m = RawFetch(url=url, ua="smartphone", status_code=200, final_url=url, headers={}, html=html, evaluated=True)
        return d, m


class FakeCss:
    async def collect(self, html, base_url, user_agent=None):
        class S:
            url = base_url + "/a.css"
            content_hash = "h"
            media = ""
            content = "@media (min-width: 768px) { .a {} }"
            imported = False
            width_query_count = 1
            error = None
            evaluated = True
        return type("R", (), {"sheets": [S()], "total_bytes": 10, "truncated": False})()


class FakeRender:
    async def render_page(self, url, data):
        data.rendered = RenderedPage(
            viewport_meta_raw="width=device-width, initial-scale=1",
            scroll_width=360,
            device_width=360,
            overflowing=[],
            tap_targets=[],
            text_nodes=[{"font_size_px": 16.0, "char_count": 50}],
            form_fields=[16.0],
            overlays=[],
        )
        data.rendered.evaluated = True
        return data.rendered


def _service():
    svc = MobileAuditService()
    svc._http = FakeHttp()
    svc._css = FakeCss()
    svc._render = FakeRender()
    return svc


def test_crawl_page_stores_collected_data_and_static_rules():
    import asyncio

    async def main():
        svc = _service()
        data = await svc.crawl_page("https://example.com/p", "audit1", "audit1:https://example.com/p")
        assert data.desktop.evaluated
        assert len(data.css_sheets) == 1
        # rule results upserted into Redis pages hash
        from app.modules.category_check.mobile.events import MobileEventBus

        ps = MobileEventBus.get_page_state("audit1", "https://example.com/p")
        assert ps["status"] == "completed"
        assert any(r["rule_id"] == "viewport_present" for r in ps["rule_results"])
        assert any(r["rule_id"] == "responsive_css" for r in ps["rule_results"])
        # collected data retrievable by page_id
        back = await svc._get_collected_data("audit1", "audit1:https://example.com/p")
        assert back is not None
        assert back.desktop.html == data.desktop.html

    asyncio.run(main())


def test_render_page_adds_rendered_rules():
    import asyncio

    async def main():
        svc = _service()
        await svc.crawl_page("https://example.com/p", "audit2", "audit2:https://example.com/p")
        await svc.render_page("https://example.com/p", "audit2", "audit2:https://example.com/p")
        from app.modules.category_check.mobile.events import MobileEventBus

        ps = MobileEventBus.get_page_state("audit2", "https://example.com/p")
        rule_ids = {r["rule_id"] for r in ps["rule_results"]}
        # rendered rules present (e.g. viewport_zoom, font_legibility)
        assert "viewport_zoom" in rule_ids or "font_legibility" in rule_ids

    asyncio.run(main())


def test_finalize_audit_exactly_once():
    import asyncio

    async def main():
        svc = _service()
        await svc.crawl_page("https://example.com/p", "audit3", "audit3:https://example.com/p")
        await svc.render_page("https://example.com/p", "audit3", "audit3:https://example.com/p")
        r1 = await svc.finalize_audit("audit3")
        r2 = await svc.finalize_audit("audit3")
        assert r1["status"] == "completed"
        assert r2["status"] == "completed"
        assert r1["completed_at"] == r2["completed_at"]

    asyncio.run(main())


def test_partial_coverage_label():
    import asyncio

    async def main():
        svc = _service()
        # only one page discovered but total_pages says 5
        await svc.crawl_page("https://example.com/p", "audit4", "audit4:https://example.com/p")
        await svc.render_page("https://example.com/p", "audit4", "audit4:https://example.com/p")
        # override discovered counter to simulate 5 total, 1 done
        from app.modules.category_check.mobile.events import MobileEventBus

        MobileEventBus.set_audit_state("audit4", total_pages=5)
        r = await svc.finalize_audit("audit4")
        assert r["coverage_label"] == "partial"
        assert r["coverage"] < 0.8

    asyncio.run(main())
