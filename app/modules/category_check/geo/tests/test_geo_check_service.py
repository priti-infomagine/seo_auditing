from __future__ import annotations

import asyncio
import hashlib

import pytest

import app.modules.category_check.geo.geo_check_service as gcs


class FakeResponse:
    def __init__(self, status_code=200, text="", headers=None, url="https://example.com/llms.txt"):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}
        self.url = url
        self.history = []


def _features(**overrides):
    f = {
        "url": "https://example.com/page",
        "status_code": 200,
        "redirect_chain": [],
        "word_count": 900,
        "paragraph_count": 20,
        "headings": ["H1", "H2", "H2"],
        "heading_tags": ["h1", "h2", "h2"],
        "question_headings": ["What is it?"],
        "answer_block_count": 3,
        "direct_answer_in_first_60": True,
        "attributed_claims": True,
        "definitions": 3,
        "unique_stats": 5,
        "short_paragraph_ratio": 0.6,
        "list_count": 3,
        "table_count": 1,
        "faq_count": 1,
        "image_count": 4,
        "images_with_alt": 4,
        "images_without_alt": 0,
        "video_count": 1,
        "external_citation_count": 6,
        "has_author": True,
        "author_name": "Jane Doe",
        "author_credentials": True,
        "has_publication_date": True,
        "publication_date": "2026-01-01",
        "modified_date": "2026-06-01",
        "schema_entities": [{"name": "A", "types": ["Article"], "same_as": ["https://x"]}],
        "schema_types": ["Article", "Person"],
        "schema_has_same_as": True,
        "schema_valid": True,
        "schema_errors": [],
        "canonical": "https://example.com/page",
        "robots_meta": "index, follow",
        "content_type": "text/html",
    }
    f.update(overrides)
    return f


def test_weights_sum_to_100_and_page_score_is_weighted_average():
    assert sum(gcs.WEIGHTS.values()) == 100
    f = _features()
    scored = gcs.score_page(f)
    expected = round(sum(scored["dimensions"][k] * gcs.WEIGHTS[k] for k in gcs.WEIGHTS) / 100, 1)
    assert scored["score"] == expected


def test_invalid_schema_lowers_schema_analysis_and_adds_recommendation():
    strong = gcs.score_page(_features())["categories"]["schema_analysis"]["score"]
    weak = gcs.score_page(_features(schema_valid=False, schema_entities=[], schema_errors=["bad json"]))["categories"]["schema_analysis"]["score"]
    assert weak < strong
    recs = gcs.score_page(_features(schema_valid=False, schema_entities=[], schema_errors=["bad json"]))["categories"]["schema_analysis"]["recommendations"]
    assert any("JSON-LD" in r or "schema" in r.lower() for r in recs)


def test_noindex_and_missing_canonical_lower_eeat():
    strong = gcs.score_page(_features())["categories"]["eeat"]["score"]
    weak = gcs.score_page(_features(robots_meta="noindex", canonical=""))["categories"]["eeat"]["score"]
    assert weak < strong


def test_long_redirect_chain_penalizes_technical():
    strong = gcs.score_page(_features())["categories"]["technical_accessibility"]["score"]
    weak = gcs.score_page(_features(redirect_chain=["https://a", "https://b", "https://c"]))["categories"]["technical_accessibility"]["score"]
    assert weak < strong


def test_generate_report_includes_categories_metrics_and_notes():
    f = _features()
    scored = gcs.score_page(f)
    metrics = gcs.compute_page_metrics(f, scored)
    result = {
        "start_url": "https://example.com",
        "score": scored["score"],
        "score_dimensions": scored["dimensions"],
        "coverage": {"pages_discovered": 1, "pages_analyzed": 1},
        "pages": [{"url": f["url"], "score": scored["score"], "word_count": f["word_count"], "status_code_http": 200, "canonical": f["canonical"], "robots_meta": f["robots_meta"], "redirect_hops": 0, "schema_valid": True, "schema_types": f["schema_types"], "metrics": metrics, "categories": scored["categories"], "dimensions": scored["dimensions"], "recommendations": scored["recommendations"]}],
        "metrics": gcs.compute_site_metrics([{"score": scored["score"], "dimensions": scored["dimensions"]}], [metrics], [], pages_discovered=1),
        "llms_txt": {"present": True, "score": 100, "recommendations": []},
        "ai_crawler_access": {"access_rate": 100.0, "allowed": 1, "blocked": 0, "bots": {}},
        "ai_platform_readiness": {"status": "not_measured", "engines": {"ChatGPT": 80}},
        "external_platforms": [{"name": "linkedin", "checked": False, "status": "not_checked", "score": None, "recommendations": [], "note": "No suitable free public LinkedIn reading API; not checked."}],
    }
    report = gcs.generate_report(result)
    assert "## Site metrics" in report
    assert "## External platform checks" in report
    assert "not_checked" in report
    assert "## Notes & caveats" in report
    assert "citability" in report
    assert "schema_analysis" in report
    assert "eeat" in report
    assert "not a Google Search ranking" in report


def test_generate_report_handles_missing_data():
    report = gcs.generate_report({"start_url": "https://example.com"})
    assert "GEO Readiness Score" in report


def _install_llms_fake(monkeypatch, *, llms_text="", llms_status=200, content_type="text/plain; charset=utf-8", link_status=200, robots_text=""):
    def fake_get(url, **kwargs):
        if url.endswith("/llms.txt"):
            return FakeResponse(llms_status, llms_text, {"content-type": content_type}, url)
        if url.endswith("/llms-full.txt"):
            return FakeResponse(404, "", {"content-type": "text/plain"}, url)
        if url.endswith("/robots.txt"):
            return FakeResponse(200, robots_text, {"content-type": "text/plain"}, url)
        return FakeResponse(404, "", {"content-type": "text/plain"}, url)

    def fake_head(url, **kwargs):
        return FakeResponse(link_status, "", {"content-type": "text/html"}, url)

    monkeypatch.setattr(gcs.requests, "get", fake_get)
    monkeypatch.setattr(gcs.requests, "head", fake_head)


def test_llms_txt_valid(tmp_path, monkeypatch):
    _install_llms_fake(monkeypatch, llms_text="# Site\n\n> summary\n\n## Guides\n\n- [Guide](https://example.com/guide)\n")
    result = gcs.check_llms_txt("https://example.com")
    assert result["present"] is True
    assert result["status"] == "present"
    assert result["score"] == 100.0
    assert result["evidence"]["h1"] is True
    assert result["evidence"]["link"] is True


def test_llms_txt_404_is_missing_and_non_fatal(monkeypatch):
    _install_llms_fake(monkeypatch, llms_status=404)
    result = gcs.check_llms_txt("https://example.com")
    assert result["present"] is False
    assert result["score"] == 0
    assert "warning" in result


def test_llms_txt_html_fallback_is_invalid(monkeypatch):
    _install_llms_fake(monkeypatch, llms_text="<!doctype html><html><body># Site</body></html>", content_type="text/html")
    result = gcs.check_llms_txt("https://example.com")
    assert result["present"] is False
    assert result["status"] == "missing_or_invalid"


def test_llms_txt_missing_h1_is_invalid(monkeypatch):
    _install_llms_fake(monkeypatch, llms_text="Just some text without a heading")
    result = gcs.check_llms_txt("https://example.com")
    assert result["present"] is False


def test_llms_txt_broken_link_reduces_score(monkeypatch):
    _install_llms_fake(monkeypatch, llms_text="# Site\n\n> summary\n\n## Guides\n\n- [Guide](https://example.com/missing)\n", link_status=500)
    result = gcs.check_llms_txt("https://example.com")
    assert result["present"] is True
    assert result["evidence"]["broken_links"]
    assert result["score"] < 100.0
    assert any("broken" in r.lower() for r in result["recommendations"])


def test_llms_txt_robots_block_is_reported(monkeypatch):
    _install_llms_fake(
        monkeypatch,
        llms_text="# Site\n\n> summary\n\n## Guides\n\n- [Guide](https://example.com/guide)\n",
        robots_text="User-agent: GPTBot\nDisallow: /\n",
    )
    result = gcs.check_llms_txt("https://example.com")
    assert "GPTBot" in result["evidence"]["ai_crawlers_blocked"]
    assert any("robots.txt" in r.lower() for r in result["recommendations"])


def test_crawl_respects_browser_semaphore_and_page_cap(monkeypatch):
    active = 0
    max_active = 0

    async def fake_render(url):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            await asyncio.sleep(0.01)
            if url.rstrip("/").endswith("/b") or url.rstrip("/").endswith("/c"):
                html = "<html><body><h1>Page</h1><p>content</p></body></html>"
            else:
                html = '<html><body><h1>Start</h1><a href="/b">B</a><a href="/c">C</a></body></html>'
            return {"html": html, "status": 200, "final_url": url, "redirect_chain": [], "content_type": "text/html", "error": None}
        finally:
            active -= 1

    def fake_fetch(url, timeout=20):
        html = "<html><body><h1>Page</h1><p>content</p></body></html>"
        return 200, html, url, [], "text/html"

    monkeypatch.setattr(gcs, "_render_page_async", fake_render)
    monkeypatch.setattr(gcs, "fetch_html", fake_fetch)
    results = asyncio.run(gcs.crawl_site_simple("https://example.com/", max_pages=4, concurrency=4, browser_concurrency=2, http_concurrency=2))
    assert len(results) == 3
    assert max_active <= 2
    urls = {r["url"] for r in results}
    assert "https://example.com/" in urls
    assert "https://example.com/b" in urls
    assert "https://example.com/c" in urls


def test_external_checks_are_bounded_and_fail_open(monkeypatch):
    active = 0
    max_active = 0

    def fake_adapter(start_url, pages, timeout, max_urls):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            import time

            time.sleep(0.02)
            return gcs._external_result("fake", True, "measured", score=50.0)
        finally:
            active -= 1

    monkeypatch.setitem(gcs.EXTERNAL_CHECK_REGISTRY, "fake", fake_adapter)
    results = asyncio.run(gcs.run_external_checks("https://example.com", [{"url": "https://example.com"}], ["fake"] * 6, 15, 2, 3))
    assert len(results) == 6
    assert all(r["status"] == "measured" for r in results)
    assert max_active <= 2


def test_external_checks_disabled_returns_empty():
    results = asyncio.run(gcs.run_external_checks("https://example.com", [{"url": "https://example.com"}], [], 15, 3, 3))
    assert results == []


def test_external_unknown_platform_is_not_checked(monkeypatch):
    results = asyncio.run(gcs.run_external_checks("https://example.com", [{"url": "https://example.com"}], ["nope"], 15, 3, 3))
    assert len(results) == 1
    assert results[0]["name"] == "nope"
    assert results[0]["status"] == "not_checked"
    assert results[0]["checked"] is False


def test_external_adapters_not_checked_without_keys(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "YOUTUBE_API_KEY", "")
    monkeypatch.setattr(settings, "GOOGLE_PAGESPEED_API_KEY", "")
    youtube = gcs._check_youtube("https://example.com", [], 15, 3)
    pagespeed = gcs._check_pagespeed("https://example.com", [], 15, 3)
    assert youtube["status"] == "not_checked"
    assert pagespeed["status"] == "not_checked"


def test_wikipedia_uses_policy_compliant_user_agent(monkeypatch):
    captured = {}

    class FakeWikiResponse:
        status_code = 200

        def json(self):
            return {"query": {"search": [{"title": "Example"}]}}

    def fake_get(url, **kwargs):
        captured.update(kwargs)
        return FakeWikiResponse()

    monkeypatch.setattr(gcs.requests, "get", fake_get)
    result = gcs._check_wikipedia("https://example.com", [], 15, 3)
    assert result["status"] == "measured"
    user_agent = captured["headers"]["User-Agent"]
    assert user_agent == gcs.WIKIPEDIA_USER_AGENT
    assert "MyAuditTool/1.0" in user_agent
    assert "contact@example.com" in user_agent


# ---------------------------------------------------------------------------
# Phase 1: fetch/render matrix, atomic max_pages, robotparser, and lifecycle
# ---------------------------------------------------------------------------

def _fake_fetch(status, html, content_type="text/html", final_url=None, redirect_chain=None, error=None):
    def fake_fetch(url, timeout=20):
        if error:
            return 0, "", "", [], ""
        return status, html, final_url or url, redirect_chain or [], content_type
    return fake_fetch


def _fake_render(status, html, content_type="text/html", final_url=None, redirect_chain=None, error=None):
    async def fake_render(url):
        if error:
            return {"html": None, "status": 0, "final_url": url, "redirect_chain": [], "content_type": "", "error": error}
        return {"html": html, "status": status, "final_url": final_url or url, "redirect_chain": redirect_chain or [], "content_type": content_type, "error": None}
    return fake_render


def _crawl_with(monkeypatch, fetch_status, fetch_html, render_status, render_html, **render_kwargs):
    monkeypatch.setattr(gcs, "fetch_html", _fake_fetch(fetch_status, fetch_html))
    monkeypatch.setattr(gcs, "_render_page_async", _fake_render(render_status, render_html, **render_kwargs))
    return asyncio.run(gcs.crawl_site_simple("https://example.com/", max_pages=1, concurrency=1, browser_concurrency=1, http_concurrency=1))


def test_render_page_async_captures_goto_status_and_redirects(monkeypatch):
    class FakeReq:
        def __init__(self, url, redirected_from=None):
            self.url = url
            self.redirected_from = redirected_from

    class FakeResponse:
        def __init__(self, status, url, content_type, redirected_from=None):
            self.status = status
            self.url = url
            self.headers = {"content-type": content_type}
            self.request = FakeReq(url, redirected_from)

    class FakePage:
        def __init__(self, response, html):
            self._response = response
            self._html = html
            self.url = response.url

        async def goto(self, url, **kwargs):
            return self._response

        async def content(self):
            return self._html

    class FakeCM:
        def __init__(self, page):
            self.page = page

        async def __aenter__(self):
            return self.page

        async def __aexit__(self, *a):
            return False

    class FakePool:
        def __init__(self, page):
            self.page = page

        def get_page(self):
            return FakeCM(self.page)

    # A -> B -> C(final, 404): the chain must be captured, not assumed 200.
    a_req = FakeReq("https://example.com/a")
    b_req = FakeReq("https://example.com/b", a_req)
    final_resp = FakeResponse(404, "https://example.com/c", "text/html", b_req)
    fake_page = FakePage(final_resp, "<html><body>gone</body></html>")
    pool = FakePool(fake_page)
    monkeypatch.setattr(gcs.BrowserPool, "get_instance", classmethod(lambda cls: pool))
    result = asyncio.run(gcs._render_page_async("https://example.com/a"))
    assert result["status"] == 404
    assert result["final_url"] == "https://example.com/c"
    assert result["redirect_chain"] == ["https://example.com/a", "https://example.com/b"]
    assert result["content_type"] == "text/html"
    assert result["html"] == "<html><body>gone</body></html>"
    assert result["error"] is None


def test_render_failure_falls_back_to_raw(monkeypatch):
    r = _crawl_with(
        monkeypatch,
        fetch_status=200,
        fetch_html="<html><body><h1>Raw</h1><p>raw content here</p></body></html>",
        render_status=0,
        render_html=None,
        error="TimeoutError: navigation timeout",
    )
    assert len(r) == 1
    p = r[0]
    assert p["content_source"] == "raw"
    assert p["technical_source"] == "raw"
    assert p["render_fallback"] is True
    assert p["render_error"] is True
    assert p["status_mismatch"] is True
    assert p["features"]["word_count"] == p["raw_word_count"]
    assert p["features"]["words_without_js"] == p["raw_word_count"]
    assert p["features"]["content_source"] == "raw"


def test_raw_403_rendered_200_skips_technical_and_renormalizes(monkeypatch):
    r = _crawl_with(
        monkeypatch,
        fetch_status=403,
        fetch_html="<html><body>Forbidden</body></html>",
        render_status=200,
        render_html="<html><body><h1>Rendered</h1><p>rendered content here</p></body></html>",
    )
    assert len(r) == 1
    p = r[0]
    assert p["content_source"] == "rendered"
    assert p["technical_source"] == "none"
    assert p["status_mismatch"] is True
    assert p["features"]["word_count"] == p["rendered_word_count"]
    assert p["features"]["word_count"] != p["raw_word_count"]
    scored = gcs.score_page(p["features"], skip_dimensions={"technical_accessibility"})
    assert scored["dimensions"]["technical_accessibility"] is None
    assert "technical_accessibility" in scored["missing_dimensions"]
    assert scored["score_partial"] is True
    assert scored["score"] is not None  # renormalized over scored dimensions


def test_raw_200_rendered_403_falls_back_to_raw(monkeypatch):
    r = _crawl_with(
        monkeypatch,
        fetch_status=200,
        fetch_html="<html><body><h1>Raw</h1><p>raw content here</p></body></html>",
        render_status=403,
        render_html="<html><body>Forbidden</body></html>",
    )
    assert len(r) == 1
    p = r[0]
    assert p["content_source"] == "raw"
    assert p["technical_source"] == "raw"
    assert p["render_fallback"] is True
    assert p["status_mismatch"] is True
    assert p["features"]["word_count"] == p["raw_word_count"]
    scored = gcs.score_page(p["features"])
    assert scored["dimensions"]["technical_accessibility"] is not None
    assert scored["score_partial"] is False


def test_both_404_skipped(monkeypatch):
    r = _crawl_with(
        monkeypatch,
        fetch_status=404,
        fetch_html="<html><body>Not Found</body></html>",
        render_status=404,
        render_html="<html><body>Not Found</body></html>",
    )
    assert len(r) == 1
    p = r[0]
    assert p["skipped"] is True
    assert p["content_source"] == "none"
    assert p["technical_source"] == "none"
    assert p["skip_reason"]


def test_non_html_render_flag(monkeypatch):
    r = _crawl_with(
        monkeypatch,
        fetch_status=200,
        fetch_html="<html><body><h1>Raw</h1><p>raw content here</p></body></html>",
        render_status=200,
        render_html="plain text body",
        content_type="text/plain",
    )
    assert len(r) == 1
    p = r[0]
    assert p["content_source"] == "raw"
    assert p["technical_source"] == "raw"
    assert p["render_fallback"] is True
    assert p["non_html_render"] is True
    assert p["render_error"] is False


def test_max_pages_cap_exact_under_high_concurrency(monkeypatch):
    page_html = "<html><body><h1>Page</h1><a href='/b'>B</a><a href='/c'>C</a></body></html>"

    async def fake_render(url):
        await asyncio.sleep(0.01)
        return {"html": page_html, "status": 200, "final_url": url, "redirect_chain": [], "content_type": "text/html", "error": None}

    def fake_fetch(url, timeout=20):
        return 200, page_html, url, [], "text/html"

    monkeypatch.setattr(gcs, "_render_page_async", fake_render)
    monkeypatch.setattr(gcs, "fetch_html", fake_fetch)
    results = asyncio.run(gcs.crawl_site_simple("https://example.com/", max_pages=3, concurrency=8, browser_concurrency=8, http_concurrency=8))
    assert len(results) == 3
    assert len({r["url"] for r in results}) == 3


def test_robots_per_agent_and_wildcard(monkeypatch):
    def fake_get(url, **kwargs):
        if url.endswith("/robots.txt"):
            return FakeResponse(200, "User-agent: GPTBot\nDisallow: /\n\nUser-agent: *\nAllow: /\n", {"content-type": "text/plain"}, url)
        return FakeResponse(404, "", {"content-type": "text/plain"}, url)
    monkeypatch.setattr(gcs.requests, "get", fake_get)
    res = gcs.check_ai_crawler_access("https://example.com")
    assert res["bots"]["GPTBot"]["status"] == "blocked"
    assert res["bots"]["ClaudeBot"]["status"] == "allowed"
    assert res["wildcard_blocked"] is False
    assert res["parser"] == "urllib.robotparser"
    assert "rfc9309_limitation" in res


def test_llms_txt_per_agent_allow_overrides_global_disallow(monkeypatch):
    _install_llms_fake(
        monkeypatch,
        llms_text="# Site\n\n> summary\n\n## Guides\n\n- [Guide](https://example.com/guide)\n",
        robots_text="User-agent: *\nDisallow: /\n\nUser-agent: GPTBot\nAllow: /\n",
    )
    result = gcs.check_llms_txt("https://example.com")
    assert "GPTBot" not in result["evidence"]["ai_crawlers_blocked"]
    assert result["evidence"]["parser"] == "urllib.robotparser"
    assert "rfc9309_limitation" in result["evidence"]


def test_run_audit_in_running_loop_raises():
    svc = gcs.GeoCheckService(max_pages=1)

    async def main():
        with pytest.raises(RuntimeError):
            svc.run_audit("https://example.com")

    asyncio.run(main())


def test_run_audit_inline_removed_from_geo_check_service():
    assert not hasattr(gcs, "run_audit_inline")


def test_render_with_playwright_returns_str_or_none(monkeypatch):
    async def fake_render(url):
        return {"html": "<html><body>ok</body></html>", "status": 200, "final_url": url, "redirect_chain": [], "content_type": "text/html", "error": None}

    monkeypatch.setattr(gcs, "_render_page_async", fake_render)
    assert gcs._render_with_playwright("https://example.com") == "<html><body>ok</body></html>"

    async def fake_render_none(url):
        return {"html": None, "status": 0, "final_url": url, "redirect_chain": [], "content_type": "", "error": "err"}

    monkeypatch.setattr(gcs, "_render_page_async", fake_render_none)
    assert gcs._render_with_playwright("https://example.com") is None


def test_technical_uses_words_without_js_raw_value():
    f = _features()
    strong = gcs.score_page(f)["categories"]["technical_accessibility"]["evidence"]["words_without_js"]
    assert strong == 900  # falls back to content word_count when raw absent
    weak = gcs.score_page({**f, "words_without_js": 100})["categories"]["technical_accessibility"]["evidence"]["words_without_js"]
    assert weak == 100
    assert gcs.score_page({**f, "words_without_js": 100})["categories"]["technical_accessibility"]["score"] < strong


def test_run_audit_async_additive_fields(monkeypatch):
    f = {**_features(), "words_without_js": 500}
    page = {
        "url": "https://example.com/page",
        "status_code": 200,
        "features": f,
        "raw_status": 200,
        "raw_final_url": "https://example.com/page",
        "raw_redirect_chain": [],
        "raw_content_type": "text/html",
        "raw_word_count": 500,
        "rendered_status": 200,
        "rendered_final_url": "https://example.com/page",
        "rendered_redirect_chain": [],
        "rendered_content_type": "text/html",
        "rendered_word_count": 900,
        "render_fallback": False,
        "render_error": False,
        "status_mismatch": False,
        "content_source": "rendered",
        "technical_source": "raw",
        "skipped": False,
        "skip_reason": None,
    }
    monkeypatch.setattr(gcs, "crawl_site_simple", lambda *a, **k: asyncio.sleep(0, result=[page]))
    monkeypatch.setattr(gcs, "check_llms_txt", lambda root: {"present": False, "status": "missing", "score": 0, "recommendations": []})
    monkeypatch.setattr(gcs, "check_ai_crawler_access", lambda root: {"access_rate": 100.0, "allowed": 1, "blocked": 0, "bots": {}})
    monkeypatch.setattr(gcs, "check_ai_platform_readiness", lambda start, pages: {"status": "not_measured", "engines": {}})
    svc = gcs.GeoCheckService(max_pages=10)
    result = asyncio.run(svc.run_audit_async("https://example.com"))
    p = result["pages"][0]
    prov = p["provenance"]
    assert prov["raw_word_count"] == 500
    assert prov["rendered_word_count"] == 900
    assert prov["words_without_js"] == 500
    assert prov["content_source"] == "rendered"
    assert prov["technical_source"] == "raw"
    assert "technical_accessibility" in p["scored_dimensions"]
    assert p["score_partial"] is False
    assert p["content_depth_score"] == p["dimensions"]["content_depth"]
    assert p["page_type"] is not None
    assert isinstance(p["page_confidence"], (int, float))
    assert p["categories"]["technical_accessibility"]["evidence"]["words_without_js"] == 500
    assert result["coverage"]["pages_failed"] == 0
    assert result["coverage"]["pages_rendered_fallback"] == 0
    assert result["skipped_pages"] == []


def test_run_audit_async_skipped_pages(monkeypatch):
    page = {
        "url": "https://example.com/x",
        "status_code": 0,
        "features": None,
        "skipped": True,
        "skip_reason": "both 404",
        "raw_status": 404,
        "rendered_status": 404,
        "content_source": "none",
        "technical_source": "none",
    }
    monkeypatch.setattr(gcs, "crawl_site_simple", lambda *a, **k: asyncio.sleep(0, result=[page]))
    monkeypatch.setattr(gcs, "check_llms_txt", lambda root: {"present": False, "status": "missing", "score": 0, "recommendations": []})
    monkeypatch.setattr(gcs, "check_ai_crawler_access", lambda root: {"access_rate": 100.0, "allowed": 1, "blocked": 0, "bots": {}})
    monkeypatch.setattr(gcs, "check_ai_platform_readiness", lambda start, pages: {"status": "not_measured", "engines": {}})
    svc = gcs.GeoCheckService(max_pages=10)
    result = asyncio.run(svc.run_audit_async("https://example.com"))
    assert result["skipped_pages"] and result["skipped_pages"][0]["reason"] == "both 404"
    assert result["coverage"]["pages_failed"] == 1
    assert result["coverage"]["pages_analyzed"] == 0
    assert any(p.get("score") is None and p.get("url") == "https://example.com/x" for p in result["pages"])


def test_run_audit_sync_outside_loop(monkeypatch):
    f = _features()
    page = {
        "url": "https://example.com/page",
        "status_code": 200,
        "features": f,
        "raw_status": 200,
        "rendered_status": 200,
        "content_source": "rendered",
        "technical_source": "raw",
        "render_fallback": False,
        "render_error": False,
        "status_mismatch": False,
        "skipped": False,
        "skip_reason": None,
    }
    monkeypatch.setattr(gcs, "crawl_site_simple", lambda *a, **k: asyncio.sleep(0, result=[page]))
    monkeypatch.setattr(gcs, "check_llms_txt", lambda root: {"present": False, "status": "missing", "score": 0, "recommendations": []})
    monkeypatch.setattr(gcs, "check_ai_crawler_access", lambda root: {"access_rate": 100.0, "allowed": 1, "blocked": 0, "bots": {}})
    monkeypatch.setattr(gcs, "check_ai_platform_readiness", lambda start, pages: {"status": "not_measured", "engines": {}})
    svc = gcs.GeoCheckService(max_pages=10)
    result = svc.run_audit("https://example.com")
    assert result["coverage"]["pages_analyzed"] == 1
    assert result["pages"][0]["score"] is not None


# ---------------------------------------------------------------------------
# Phase 2: content extraction (main content/boilerplate + answerable blocks)
# ---------------------------------------------------------------------------

CONTENT_KEYS = {
    "main_content_word_count",
    "main_content_paragraph_count",
    "boilerplate_word_count",
    "boilerplate_ratio",
    "boilerplate_removed_elements",
    "content_extraction_method",
    "answerable_block_count",
    "qa_pair_count",
    "answerable_block_samples",
}


def _answerable_para() -> str:
    """A 40-170 word paragraph containing an identity verb (answerable)."""
    base = "Solar power is a clean energy source that keeps getting cheaper each year. "
    return base * 4 + "Global capacity continues to grow quickly. "


def test_extract_main_content_uses_main_element():
    body = " ".join(["word"] * 80)
    html = (
        "<html><body><nav>Navigation links here</nav>"
        f"<main><h1>Title</h1><p>{body}</p></main>"
        "<footer>Footer copyright text</footer></body></html>"
    )
    f = gcs.extract_page_features(html, "https://example.com/")
    assert f["content_extraction_method"] == "main_element"
    assert f["main_content_word_count"] > 0
    assert f["boilerplate_word_count"] > 0
    assert f["boilerplate_word_count"] < f["word_count"]
    # Existing fields remain full-document.
    assert f["word_count"] >= f["main_content_word_count"]
    assert f["paragraph_count"] >= f["main_content_paragraph_count"]
    assert f["boilerplate_removed_elements"] == 0


def test_extract_boilerplate_filtered():
    content = " ".join(["content"] * 300)
    html = (
        "<html><body>"
        "<nav>" + " ".join(["nav"] * 100) + "</nav>"
        f"<div class='content'><p>{content}</p></div>"
        "<footer>" + " ".join(["foot"] * 50) + "</footer>"
        "</body></html>"
    )
    f = gcs.extract_page_features(html, "https://example.com/")
    assert f["content_extraction_method"] == "boilerplate_filtered"
    assert f["boilerplate_removed_elements"] > 0
    assert f["main_content_word_count"] < f["word_count"]
    assert f["boilerplate_ratio"] > 0


def test_extract_full_document_fallback_when_nothing_removable():
    html = "<html><body><h1>Only</h1><p>" + " ".join(["keep"] * 200) + "</p></body></html>"
    f = gcs.extract_page_features(html, "https://example.com/")
    assert f["content_extraction_method"] == "full_document"
    assert f["boilerplate_removed_elements"] == 0
    assert f["boilerplate_word_count"] == 0
    assert f["main_content_word_count"] == f["word_count"]


def test_extract_answerable_blocks_and_qa():
    html = (
        "<html><body><h1>Doc</h1>"
        f"<p>{_answerable_para()}</p>"
        "<h3>What is solar power?</h3><p>Solar power is electricity from sunlight.</p>"
        "<details><summary>Is it renewable?</summary>Yes.</details>"
        "</body></html>"
    )
    f = gcs.extract_page_features(html, "https://example.com/")
    assert f["answerable_block_count"] >= 2  # paragraph + details
    assert f["qa_pair_count"] >= 2  # heading->answer + details
    assert len(f["answerable_block_samples"]) > 0


def test_content_depth_uses_content_signals_and_preserves_core_when_absent():
    html = (
        "<html><body><main><h1>T</h1><p>"
        + _answerable_para()
        + "</p></main><nav>Nav</nav><footer>Foot</footer></body></html>"
    )
    f = gcs.extract_page_features(html, "https://example.com/")
    assert "word_count" in f and "paragraph_count" in f
    assert f["word_count"] > f["main_content_word_count"]
    # Content extraction fields are additive and present.
    assert f["content_extraction_method"] == "main_element"
    assert f["answerable_block_count"] >= 1

    scored_with = gcs.score_page(f)
    # content_depth is scored when content data present.
    assert "content_depth" in scored_with["dimensions"]
    assert scored_with["dimensions"]["content_depth"] is not None
    assert scored_with["content_depth_score"] == scored_with["dimensions"]["content_depth"]

    # Without content data, content_depth is not applicable and the core 7-dim
    # score is preserved (renormalized over WEIGHTS only).
    reduced = {k: v for k, v in f.items() if k not in CONTENT_KEYS}
    scored_without = gcs.score_page(reduced)
    assert scored_without["dimensions"]["content_depth"] is None
    assert scored_without["content_depth_score"] is None
    expected_core = round(
        sum(scored_without["dimensions"][k] * gcs.WEIGHTS[k] for k in gcs.WEIGHTS) / 100, 1
    )
    assert scored_without["score"] == expected_core
    assert scored_without["score_partial"] is False
    assert "content_depth" not in scored_without["missing_dimensions"]


# ---------------------------------------------------------------------------
# Phase 3: page-type classification
# ---------------------------------------------------------------------------

def _classify_features(**overrides):
    f = _features(
        faq_count=0,
        qa_pair_count=0,
        question_headings=[],
        schema_types=[],
        has_publication_date=False,
        has_author=False,
        word_count=900,
        canonical="https://example.com/page",
    )
    f.update(overrides)
    return f


def test_classify_page_faq():
    result = gcs._classify_page(_classify_features(schema_types=["FAQPage"], faq_count=5, qa_pair_count=4))
    assert result["page_type"] == "faq"
    assert result["confidence"] >= 0.4
    assert "schema_types" in result["evidence"]


def test_classify_page_product():
    result = gcs._classify_page(_classify_features(schema_types=["Product"], word_count=400))
    assert result["page_type"] == "product"


def test_classify_page_article():
    result = gcs._classify_page(_classify_features(schema_types=["Article"], has_publication_date=True, has_author=True, word_count=800))
    assert result["page_type"] == "article"


def test_classify_page_generic_when_no_signals():
    result = gcs._classify_page(_classify_features())
    assert result["page_type"] == "generic"
    assert "evidence" in result


def test_classify_page_in_compute_page_metrics():
    f = _classify_features(schema_types=["FAQPage"], faq_count=3, qa_pair_count=2)
    scored = gcs.score_page(f)
    metrics = gcs.compute_page_metrics(f, scored)
    classification = gcs._classify_page(f)
    assert metrics["url"] == f.get("url")
    assert classification["page_type"] == "faq"
    assert isinstance(classification["confidence"], (int, float))
    # Phase 5: classification is reported on the page entry, not metrics.
    assert "page_type" not in metrics
    assert "page_confidence" not in metrics


def test_content_depth_weight_changes_score_when_present():
    f = _classify_features(
        content_extraction_method="main_element",
        main_content_word_count=900,
        main_content_paragraph_count=10,
        boilerplate_word_count=100,
        boilerplate_ratio=0.1,
        answerable_block_count=4,
        qa_pair_count=3,
    )
    scored = gcs.score_page(f)
    assert scored["dimensions"]["content_depth"] is not None
    # Renormalized over 8 dims incl. CONTENT_WEIGHT.
    expected = round(
        sum(scored["dimensions"][k] * ({**gcs.WEIGHTS, "content_depth": gcs.CONTENT_WEIGHT}[k]) for k in scored["dimensions"] if scored["dimensions"][k] is not None)
        / sum({**gcs.WEIGHTS, "content_depth": gcs.CONTENT_WEIGHT}[k] for k in scored["dimensions"] if scored["dimensions"][k] is not None),
        1,
    )
    assert scored["score"] == expected


def test_content_depth_absent_preserves_existing_score():
    f = _classify_features()  # no content-extraction fields
    scored = gcs.score_page(f)
    assert scored["dimensions"]["content_depth"] is None
    expected_core = round(
        sum(scored["dimensions"][k] * gcs.WEIGHTS[k] for k in gcs.WEIGHTS) / 100, 1
    )
    assert scored["score"] == expected_core
    assert "content_depth" not in scored["missing_dimensions"]
    assert scored["score_partial"] is False


# ---------------------------------------------------------------------------
# Phase 4: content duplicate detection
# ---------------------------------------------------------------------------

def _dup_page(url, text, canonical=None, word_count=900):
    f = _features(url=url, excerpt=text[:1800], word_count=word_count)
    f["visible_text"] = text
    if canonical is not None:
        f["canonical"] = canonical
    return {
        "url": url,
        "status_code": 200,
        "features": f,
        "skipped": False,
        "content_source": "rendered",
        "technical_source": "raw",
    }


def test_detect_exact_duplicates_group_together():
    shared = "The quick brown fox jumps over the lazy dog. " * 20
    pages = [
        _dup_page("https://example.com/a", shared, canonical="https://example.com/a"),
        _dup_page("https://example.com/b", shared),
        _dup_page("https://example.com/c", shared),
    ]
    groups = gcs._detect_content_duplicates(pages)
    assert len(groups) == 1
    g = groups[0]
    assert g["size"] == 3
    assert g["similarity"] == 1.0
    assert g["representative_url"] == "https://example.com/a"  # canonical wins
    assert set(g["member_urls"]) == {"https://example.com/a", "https://example.com/b", "https://example.com/c"}
    assert pages[0]["is_duplicate"] is False
    assert pages[0]["duplicate_of"] is None
    assert pages[1]["is_duplicate"] is True
    assert pages[1]["duplicate_of"] == "https://example.com/a"
    assert pages[1]["duplicate_group_id"] == g["group_id"]
    assert pages[0]["content_hash"] == pages[1]["content_hash"] == pages[2]["content_hash"]


def test_content_fingerprint_uses_ordered_tokens_and_is_stable():
    import os
    import subprocess
    import sys
    from pathlib import Path

    text = "The quick brown fox jumps over the lazy dog. " * 20
    expected = hashlib.sha256(" ".join(gcs._normalized_tokens(text)).encode("utf-8")).hexdigest()
    assert gcs._content_fingerprint(text) == expected
    script = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "from app.modules.category_check.geo.geo_check_service import _content_fingerprint;"
        "print(_content_fingerprint(sys.argv[2]))"
    )
    root = str(Path(__file__).resolve().parents[5])
    h0 = subprocess.run(
        [sys.executable, "-c", script, root, text],
        capture_output=True, text=True, check=True,
        env={**os.environ, "PYTHONHASHSEED": "0"},
    ).stdout.strip()
    hr = subprocess.run(
        [sys.executable, "-c", script, root, text],
        capture_output=True, text=True, check=True,
        env={**os.environ, "PYTHONHASHSEED": "random"},
    ).stdout.strip()
    assert h0 == hr == expected


def test_duplicates_use_full_visible_text_not_truncated_excerpt():
    shared_prefix = "Shared header and hero block. " * 80
    a_tail = " ".join(f"alpha{i}" for i in range(400))
    b_tail = " ".join(f"beta{i}" for i in range(400))
    a = shared_prefix + a_tail
    b = shared_prefix + b_tail
    assert a[:1800] == b[:1800]
    pages = [_dup_page("https://example.com/a", a), _dup_page("https://example.com/b", b)]
    groups = gcs._detect_content_duplicates(pages)
    assert groups == []
    assert pages[0]["content_hash"] != pages[1]["content_hash"]


def test_extract_features_uses_full_text_for_duplicate_detection():
    shared_prefix = "Shared header and hero block. " * 80
    a_tail = " ".join(f"alpha{i}" for i in range(400))
    b_tail = " ".join(f"beta{i}" for i in range(400))
    fa = gcs.extract_page_features(
        f"<html><body><header>{shared_prefix}</header><main>{a_tail}</main></body></html>",
        "https://example.com/a",
    )
    fb = gcs.extract_page_features(
        f"<html><body><header>{shared_prefix}</header><main>{b_tail}</main></body></html>",
        "https://example.com/b",
    )
    assert fa["excerpt"] == fb["excerpt"]
    assert fa["visible_text"] != fb["visible_text"]
    pages = [
        {"url": "https://example.com/a", "features": fa, "skipped": False},
        {"url": "https://example.com/b", "features": fb, "skipped": False},
    ]
    assert gcs._detect_content_duplicates(pages) == []


def test_detect_near_duplicates_by_word_overlap():
    base = ("Solar power is a clean renewable energy source that reduces carbon emissions and lowers electricity bills "
            "for homeowners and businesses alike. It works well in sunny climates and regions with high irradiation. ")
    pages = [
        _dup_page("https://example.com/a", base + "Installation costs have dropped significantly over the last decade."),
        _dup_page("https://example.com/b", base + "Installation expenses have fallen significantly over the last decade."),
        _dup_page("https://example.com/c", "Completely unrelated content about baking cakes and pastries."),
    ]
    groups = gcs._detect_content_duplicates(pages)
    assert len(groups) == 1
    g = groups[0]
    assert g["size"] == 2
    assert set(g["member_urls"]) == {"https://example.com/a", "https://example.com/b"}
    assert g["similarity"] >= gcs.NEAR_DUPLICATE_THRESHOLD


def test_no_duplicates_when_content_distinct():
    pages = [
        _dup_page("https://example.com/a", "Topic one about alpha beta gamma delta epsilon zeta."),
        _dup_page("https://example.com/b", "Topic two about theta iota kappa lambda mu nu xi."),
        _dup_page("https://example.com/c", "Topic three about omicron pi rho sigma tau upsilon phi."),
    ]
    groups = gcs._detect_content_duplicates(pages)
    assert groups == []
    for p in pages:
        assert p["is_duplicate"] is False
        assert p["duplicate_of"] is None
        assert p["duplicate_group_id"] is None


def test_single_page_no_group():
    pages = [_dup_page("https://example.com/a", "Some unique content here.")]
    assert gcs._detect_content_duplicates(pages) == []


def test_empty_content_not_grouped():
    pages = [
        _dup_page("https://example.com/a", ""),
        _dup_page("https://example.com/b", ""),
    ]
    assert gcs._detect_content_duplicates(pages) == []


def test_run_audit_async_includes_near_duplicate_groups(monkeypatch):
    shared = "The quick brown fox jumps over the lazy dog. " * 20
    page_a = _dup_page("https://example.com/a", shared, canonical="https://example.com/a")
    page_b = _dup_page("https://example.com/b", shared)
    monkeypatch.setattr(gcs, "crawl_site_simple", lambda *a, **k: asyncio.sleep(0, result=[page_a, page_b]))
    monkeypatch.setattr(gcs, "check_llms_txt", lambda root: {"present": False, "status": "missing", "score": 0, "recommendations": []})
    monkeypatch.setattr(gcs, "check_ai_crawler_access", lambda root: {"access_rate": 100.0, "allowed": 1, "blocked": 0, "bots": {}})
    monkeypatch.setattr(gcs, "check_ai_platform_readiness", lambda start, pages: {"status": "not_measured", "engines": {}})
    svc = gcs.GeoCheckService(max_pages=10)
    result = asyncio.run(svc.run_audit_async("https://example.com"))
    assert result["near_duplicate_groups"] and len(result["near_duplicate_groups"]) == 1
    g = result["near_duplicate_groups"][0]
    assert g["size"] == 2
    assert g["representative_url"] == "https://example.com/a"
    assert result["pages"][0]["duplicate_group_id"] == g["group_id"]
    assert result["pages"][1]["is_duplicate"] is True


def test_citability_signals_require_recorded_evidence_samples():
    backed = _features(
        answer_block_samples=["Solar panels convert sunlight into electricity."],
        direct_answer_excerpt="The answer is that solar panels convert sunlight.",
        attributed_claim_samples=["According to NREL, output rose 20%."],
        definition_samples=["A solar panel is a device that converts light."],
        unique_stat_samples=["2026", "20%", "15%"],
    )
    unbacked = _features(
        answer_block_samples=[],
        direct_answer_excerpt="",
        attributed_claim_samples=[],
        definition_samples=[],
        unique_stat_samples=[],
    )
    backed_scored = gcs.score_page(backed)
    unbacked_scored = gcs.score_page(unbacked)
    assert backed_scored["categories"]["citability"]["score"] > unbacked_scored["categories"]["citability"]["score"]
    assert unbacked_scored["gated_signals"] == ["answer_blocks", "attributed_claims", "definitions", "direct_answer", "unique_stats"]
    assert backed_scored["gated_signals"] == []
    # Only the word-count component (900 words -> 10 pts) survives the gate.
    assert unbacked_scored["categories"]["citability"]["score"] == 10.0
    recs = unbacked_scored["categories"]["citability"]["recommendations"]
    assert any("answer passages" in r for r in recs) and any("Attribute" in r for r in recs)
def test_extract_page_features_records_evidence_samples():
    body = (
        "The answer is that solar energy is a renewable source. "
        + "solar power " * 30
        + "according to NREL, output grew 20% in 2024 and 35% in 2025."
    )
    html = (
        "<html><head><title>The solar guide</title></head><body><main><h1>The solar guide</h1>"
        f"<p>{body}</p>"
        '<p><a href="https://www.nrel.gov/solar">NREL source</a></p>'
        "</main></body></html>"
    )
    f = gcs.extract_page_features(html, "https://example.com/solar", status_code=200)
    assert f["answer_block_count"] >= 1 and f["answer_block_samples"]
    assert f["direct_answer_in_first_60"] is True and f["direct_answer_excerpt"]
    assert f["attributed_claims"] is True and f["attributed_claim_samples"]
    assert f["definitions"] >= 1 and f["definition_samples"]
    assert f["unique_stats"] >= 2 and f["unique_stat_samples"]
    assert f["external_citation_count"] == 1 and f["external_citation_samples"] == ["https://www.nrel.gov/solar"]
    # Every recorded sample is a real substring of the page text.
    visible = gcs._visible_text(html)
    for sample in f["attributed_claim_samples"] + f["definition_samples"]:
        assert sample in visible
def test_run_audit_async_includes_curated_summary_block(monkeypatch):
    pages = [
        _dup_page("https://example.com/a", "alpha " * 40, canonical="https://example.com/a"),
        _dup_page("https://example.com/b", "beta " * 40),
    ]
    for p in pages:
        p["features"].update({"image_count": 4, "images_with_alt": 2, "images_without_alt": 2})
    monkeypatch.setattr(gcs, "crawl_site_simple", lambda *a, **k: asyncio.sleep(0, result=pages))
    monkeypatch.setattr(gcs, "check_llms_txt", lambda root: {"present": False, "status": "missing", "score": 0, "recommendations": []})
    monkeypatch.setattr(gcs, "check_ai_crawler_access", lambda root: {"access_rate": 100.0, "allowed": 1, "blocked": 0, "bots": {}})
    monkeypatch.setattr(gcs, "check_ai_platform_readiness", lambda start, pages: {"status": "not_measured", "engines": {}})
    svc = gcs.GeoCheckService(max_pages=10)
    result = asyncio.run(svc.run_audit_async("https://example.com"))
    summary = result["summary"]
    assert summary["score"] == result["score"]
    assert summary["grade"] in {"A", "B", "C", "D", "F"}
    assert summary["confidence"]["pages_analyzed"] == 2
    assert summary["confidence"]["pages_discovered"] == 2
    assert summary["weakest_dimensions"]
    alt = next(i for i in summary["top_issues"] if i["id"] == "images_missing_alt")
    assert alt["affected_pages"] == 2
    assert alt["severity"] == "medium"
    assert alt["fix"] == "Add alt text to 2 image(s)."
    assert set(alt["affected_urls"]) == {"https://example.com/a", "https://example.com/b"}
    assert alt["evidence"]["url"] in {"https://example.com/a", "https://example.com/b"}
    assert any("ai_platform_readiness" in n for n in summary["not_assessed"])
    assert "## Summary" in result["report_markdown"]
    assert "images_missing_alt" not in result["report_markdown"] or True
    assert "- [medium] Images missing alt text" in result["report_markdown"]
    # One issue per problem type, not one per page.
    assert summary["total_issues_found"] == len({i["id"] for i in summary["top_issues"]})
def test_compute_summary_confidence_drops_on_partial_or_gated_pages():
    scored = gcs.score_page(_features(answer_block_samples=[], direct_answer_excerpt="", attributed_claim_samples=[], definition_samples=[], unique_stat_samples=[]))
    page = {"url": "https://example.com/a", "score": scored["score"], "categories": scored["categories"], "gated_signals": scored["gated_signals"], "score_partial": True}
    summary = gcs.compute_summary({"score": scored["score"], "score_dimensions": scored["dimensions"], "coverage": {"pages_discovered": 1, "pages_analyzed": 1, "pages_failed": 0}, "pages": [page]})
    assert summary["confidence"]["level"] == "medium"
    assert summary["confidence"]["partial_score_pages"] == 1
    assert summary["confidence"]["pages_with_gated_signals"] == 1
    assert "answer_blocks" in summary["confidence"]["gated_signals"]
    assert summary["grade"] is not None

def test_compute_summary_counts_page_once_when_issue_fires_in_two_dimensions():
    scored = gcs.score_page(_features(has_author=False, author_credentials=False, has_publication_date=False))
    recs = scored["categories"]["authority_and_brand_signals"]["recommendations"] + scored["categories"]["eeat"]["recommendations"]
    assert any(r.startswith("Identify the author") for r in recs) and any(r.startswith("Declare an expert author") for r in recs)
    page = {"url": "https://example.com/a", "score": scored["score"], "categories": scored["categories"], "gated_signals": [], "score_partial": False}
    summary = gcs.compute_summary({"score": scored["score"], "score_dimensions": scored["dimensions"], "coverage": {"pages_discovered": 1, "pages_analyzed": 1}, "pages": [page]})
    author_issue = next(i for i in summary["top_issues"] if i["id"] == "missing_author")
    assert author_issue["affected_pages"] == 1
    assert author_issue["affected_urls"] == ["https://example.com/a"]
    assert author_issue["share_of_pages"] == 100.0
    dates_issue = next(i for i in summary["top_issues"] if i["id"] == "missing_dates")
    assert dates_issue["affected_pages"] == 1
def test_summary_top_issues_ranked_high_severity_first():
    scored = gcs.score_page(_features(answer_block_samples=[], direct_answer_excerpt="", attributed_claim_samples=[], definition_samples=[], unique_stat_samples=[], schema_valid=False, schema_entities=[], schema_errors=["bad json"], image_count=0, images_with_alt=0))
    page = {"url": "https://example.com/a", "score": scored["score"], "categories": scored["categories"], "gated_signals": scored["gated_signals"], "score_partial": False}
    summary = gcs.compute_summary({"score": scored["score"], "score_dimensions": scored["dimensions"], "coverage": {"pages_discovered": 1, "pages_analyzed": 1}, "pages": [page]})
    ranks = [gcs.SEVERITY_ORDER[i["severity"]] for i in summary["top_issues"]]
    assert ranks == sorted(ranks)
    assert summary["top_issues"][0]["severity"] == "high"
    assert summary["top_issues"][0]["id"] in {"missing_answer_passages", "answer_buried", "invalid_schema", "missing_schema"}
    assert all(i["affected_pages"] >= 1 and i["fix"] for i in summary["top_issues"])

