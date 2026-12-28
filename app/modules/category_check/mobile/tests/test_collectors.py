"""
Collector tests — mocked httpx (no live network) and tinycss2 CSS parsing.
"""
from __future__ import annotations

from app.modules.category_check.mobile.collectors.css import CssCollector
from app.modules.category_check.mobile.collectors.http import HttpCollector


class FakeResponse:
    def __init__(self, url, status_code, headers=None, content=b"", location=None):
        self.url = url
        self.status_code = status_code
        self.headers = headers or {}
        if location:
            self.headers["location"] = location
        self._content = content
        self.content = content

    async def aread(self):
        return self._content


class FakeClient:
    def __init__(self, responses):
        self.responses = responses  # list of FakeResponse in order

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, **kwargs):
        return self.responses.pop(0)


def test_http_collector_both_ua(monkeypatch):
    """Desktop + smartphone UA fetches; headers captured."""
    desktop_html = b"<html><head><title>T</title></head><body><p>content text here for word count testing</p></body></html>"
    mobile_html = b"<html><head><title>T</title></head><body><p>content text here for word count testing</p></body></html>"
    responses = [
        FakeResponse("https://example.com/p", 200, {"vary": "Accept-Encoding"}, desktop_html),
        FakeResponse("https://example.com/p", 200, {"x-robots-tag": "index,follow"}, mobile_html),
    ]
    monkeypatch.setattr("httpx.AsyncClient", lambda *a, **k: FakeClient(list(responses)))

    import asyncio

    async def main():
        http = HttpCollector.__new__(HttpCollector)
        from app.modules.category_check.mobile.config import MobileConfig

        http.config = MobileConfig()
        http._client = FakeClient(list(responses))
        http._owns_client = False
        d, m = await http.fetch_both("https://example.com/p")
        assert d.ua == http.config.desktop_user_agent
        assert m.ua == http.config.smartphone_user_agent
        assert d.status_code == 200 and m.status_code == 200
        assert d.evaluated and m.evaluated
        await http.close()

    asyncio.run(main())


def test_http_collector_redirect_chain_validated(monkeypatch):
    """Redirects followed manually; second hop validated."""
    html = b"<html></html>"
    responses = [
        FakeResponse("https://example.com/from", 302, {"location": "https://example.com/to"}, html),
        FakeResponse("https://example.com/to", 200, {}, html),
    ]

    import asyncio

    async def main():
        http = HttpCollector.__new__(HttpCollector)
        from app.modules.category_check.mobile.config import MobileConfig

        http.config = MobileConfig()
        http._client = FakeClient(list(responses))
        http._owns_client = False
        d, _m = await http.fetch_both("https://example.com/from")
        assert d.final_url == "https://example.com/to"
        assert len(d.redirect_hops) == 2
        await http.close()

    asyncio.run(main())


def test_http_collector_redirect_to_private_blocked(monkeypatch):
    """Redirect hop to private address blocked by SSRF."""
    html = b"<html></html>"
    responses = [
        FakeResponse("https://example.com/from", 302, {"location": "http://10.0.0.1/"}, html),
    ]

    import asyncio

    async def main():
        http = HttpCollector.__new__(HttpCollector)
        from app.modules.category_check.mobile.config import MobileConfig

        http.config = MobileConfig()
        http._client = FakeClient(list(responses))
        http._owns_client = False
        d, _m = await http.fetch_both("https://example.com/from")
        assert not d.evaluated
        assert "SSRF" in (d.error or "") or "blocked" in (d.error or "")
        await http.close()

    asyncio.run(main())


def test_http_collector_oversize_truncated(monkeypatch):
    """Oversize HTML body truncated to max_html_size."""
    big = b"x" * (3 * 1024 * 1024)
    responses = [
        FakeResponse("https://example.com/p", 200, {}, big),
        FakeResponse("https://example.com/p", 200, {}, big),
    ]

    import asyncio

    async def main():
        http = HttpCollector.__new__(HttpCollector)
        from app.modules.category_check.mobile.config import MobileConfig

        cfg = MobileConfig(max_html_size=1024)
        http.config = cfg
        http._client = FakeClient(list(responses))
        http._owns_client = False
        d, _m = await http.fetch_both("https://example.com/p")
        assert d.html_size <= cfg.max_html_size
        assert "exceeds" in (d.error or "")
        await http.close()

    asyncio.run(main())


def test_http_collector_timeout():
    """Request timeout -> not evaluated, never a pass/fail."""
    import httpx

    class TimeoutClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **k):
            raise httpx.TimeoutException("timed out")

    import asyncio

    async def main():
        http = HttpCollector.__new__(HttpCollector)
        from app.modules.category_check.mobile.config import MobileConfig

        http.config = MobileConfig()
        http._client = TimeoutClient()
        http._owns_client = False
        d, _m = await http.fetch_both("https://example.com/p")
        assert not d.evaluated
        assert "timed out" in (d.error or "")
        await http.close()

    asyncio.run(main())


def test_css_queries_counting():
    from app.modules.category_check.mobile.analysers.css_queries import (
        analyse_width_queries,
    )

    css = """
    @media screen and (min-width: 768px) { .a {} }
    @media print and (max-width: 600px) { .b {} }
    @media (width >= 500px) { .c {} }
    @supports (display: grid) { @media (min-width: 300px) { .d {} } }
    """
    result = analyse_width_queries(css)
    # print excluded; min-width (screen + nested), width (range) -> 2 distinct features
    assert result["count"] == 2
    assert result["features"] == ["min-width", "width"]
    assert "max-width" not in result["features"]  # inside a print query -> excluded
    assert result["has_width_query"] is True

    css2 = "a { color: red; } @media print { .b {} }"
    result2 = analyse_width_queries(css2)
    assert result2["count"] == 0
    assert result2["has_width_query"] is False


def test_css_collector_rejects_private_stylesheet(monkeypatch):
    """Stylesheet URL resolving to private IP is skipped."""
    html = '<link rel="stylesheet" href="https://10.0.0.1/style.css">'
    import asyncio

    from app.modules.category_check.mobile.config import MobileConfig

    async def main():
        http = HttpCollector.__new__(HttpCollector)
        http.config = MobileConfig()
        css = CssCollector(http, MobileConfig())
        result = await css.collect(html, "https://example.com/p")
        # private stylesheet rejected by SSRF -> no sheets
        assert len(result.sheets) == 0

    asyncio.run(main())


__all__ = []
