"""Tests for redirect_report: counting, states, client-side detection, SSRF hook, slim payload."""
from __future__ import annotations

import asyncio
import hashlib

import httpx

from app.modules.separate_checks.redirect_check.playwright_audit import (
    RedirectAuditResult,
    RedirectHop,
)
from app.modules.separate_checks.redirect_check.redirect_report import (
    BlockedURL,
    _content_fingerprint,
    _is_trivial_body,
    analyze_result,
    build_findings,
    build_report,
    detect_client_redirect,
    fetch_chain,
    playwright_audit_to_analyzed,
    probe_soft_404,
    public_result,
)

B = "https://site.com"


def hop(url, status, loc=None, **extra):
    return {"url": url, "status": status, "location": loc, "latency_ms": 5, **extra}


def raw(url, hops, error=None, error_type=None, **extra):
    return {"url": url, "hops": hops, "error": error, "error_type": error_type, **extra}


# ----------------------------------------------------------------- detection
def test_coming_soon_page_is_not_a_redirect():
    html = ("<html><head><style>body{background-image:url('./img.jpg')}</style></head>"
            "<body><div>Coming Soon...</div></body></html>")
    assert detect_client_redirect(html) == (None, None)


def test_meta_refresh_any_attribute_order():
    a = '<meta http-equiv="refresh" content="0; url=https://new.com/x">'
    b = '<meta content="5;URL=\'https://new.com/y\'" HTTP-EQUIV=refresh>'
    assert detect_client_redirect(a) == ("meta_refresh", "https://new.com/x")
    assert detect_client_redirect(b) == ("meta_refresh", "https://new.com/y")


def test_meta_refresh_without_url_is_just_a_reload():
    assert detect_client_redirect('<meta http-equiv="refresh" content="30">') == (None, None)


def test_js_stub_redirect_detected():
    html = "<html><script>window.location.href = 'https://new.com/';</script></html>"
    assert detect_client_redirect(html) == ("js", "https://new.com/")
    assert detect_client_redirect("<script>location.replace('/home')</script>") == ("js", "/home")


def test_js_false_positives_are_ignored():
    big_text = "word " * 400
    page = f"<body>{big_text}<script>btn.onclick=()=>{{window.location.href='/x'}}</script></body>"
    assert detect_client_redirect(page) == (None, None)            # real page with a click handler
    assert detect_client_redirect("<script>var relocation = 'x'</script>") == (None, None)
    assert detect_client_redirect("<script>if (location == 'a') {}</script>") == (None, None)
    assert detect_client_redirect("<script>a.location = 'x'</script>") == (None, None)
    assert detect_client_redirect("<script>location.href = url + '?a=1'</script>") == (None, None)


# ------------------------------------------------------------------ counting
def test_single_200_hop_is_not_a_redirect():
    a = analyze_result(raw(f"{B}/p", [hop(f"{B}/p", 200)]))
    assert a["state"] == "ok"
    assert a["redirect_count"] == 0
    assert a["redirect_type"] == "none"
    assert a["final_url"] == f"{B}/p" and a["final_status"] == 200


def test_chain_counts_only_redirect_hops():
    a = analyze_result(raw(f"{B}/a", [hop(f"{B}/a", 301, f"{B}/b"),
                                      hop(f"{B}/b", 301, "/c"),
                                      hop(f"{B}/c", 200)]))
    assert a["state"] == "redirected" and a["redirect_count"] == 2
    assert a["final_url"] == f"{B}/c"
    assert any(f["code"] == "redirect_chain" for f in build_findings(a))


def test_external_and_temporary():
    a = analyze_result(raw(f"{B}/x", [hop(f"{B}/x", 302, "https://other.com/x"),
                                      hop("https://other.com/x", 200)]))
    assert a["redirect_type"] == "external" and a["first_redirect_status"] == 302
    codes = {f["code"] for f in build_findings(a)}
    assert {"redirect_external", "temporary_redirect"} <= codes


def test_www_and_http_to_https_is_internal():
    a = analyze_result(raw("http://site.com/", [hop("http://site.com/", 301, "https://www.site.com/"),
                                                hop("https://www.site.com/", 200)]))
    assert a["redirect_type"] == "internal" and a["redirect_count"] == 1


def test_loop_unreachable_broken_and_3xx_without_location():
    loop = analyze_result(raw(f"{B}/l1", [hop(f"{B}/l1", 301, f"{B}/l2"), hop(f"{B}/l2", 301, f"{B}/l1")]))
    assert loop["state"] == "loop" and loop["final_url"] is None

    dead = analyze_result(raw("https://nope.in/", [], "Connection failed.", "dns_failure"))
    assert dead["state"] == "unreachable" and dead["final_url"] is None
    assert build_findings(dead)[0]["code"] == "dns_failure"

    gone = analyze_result(raw(f"{B}/gone", [hop(f"{B}/gone", 404)]))
    assert gone["state"] == "broken"

    no_loc = analyze_result(raw(f"{B}/n", [hop(f"{B}/n", 301)]))
    assert no_loc["state"] == "broken" and no_loc["redirect_count"] == 0


# -------------------------------------------------------- client-side / browser
def test_browser_navigation_chain_counts_as_confirmed_client_redirect():
    a = analyze_result(raw("https://infomagine.com/", [hop("https://infomagine.com/", 200),
                                                       hop("https://infomagine.in/", 200)],
                           client_signal="js", browser_checked=True))
    assert a["state"] == "redirected" and a["redirect_count"] == 1
    assert a["client_redirect"] == "confirmed" and a["redirect_type"] == "external"
    f = [x for x in build_findings(a) if x["code"] == "client_side_redirect"][0]
    assert f["severity"] == "medium"


def test_signal_without_browser_is_only_suspected_and_not_counted():
    a = analyze_result(raw(f"{B}/", [hop(f"{B}/", 200, client_signal="meta_refresh",
                                         client_target="https://new.com/")]))
    assert a["client_redirect"] == "suspected" and a["redirect_count"] == 0
    f = [x for x in build_findings(a) if x["code"] == "client_side_redirect"][0]
    assert f["severity"] == "low"


def test_browser_saw_no_navigation_clears_false_positive():
    a = analyze_result(raw(f"{B}/", [hop(f"{B}/", 200)], client_signal="js", browser_checked=True))
    assert a["client_redirect"] is None and a["redirect_count"] == 0


# ------------------------------------------------------------ fetch_chain (mock)
def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)


def test_fetch_chain_records_hops_and_absolute_locations():
    def handler(req):
        if req.url.path == "/a":
            return httpx.Response(301, headers={"location": "/b"})
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<html>ok</html>")

    async def go():
        async with _client(handler) as c:
            return await fetch_chain(c, f"{B}/a")
    r = asyncio.run(go())
    assert [h["status"] for h in r["hops"]] == [301, 200]
    assert r["hops"][0]["location"] == f"{B}/b"
    a = analyze_result(r)
    assert a["redirect_count"] == 1 and a["final_url"] == f"{B}/b"


def test_fetch_chain_flags_meta_refresh_but_not_coming_soon():
    def handler(req):
        if req.url.path == "/stub":
            return httpx.Response(200, headers={"content-type": "text/html"},
                                  text='<meta http-equiv="refresh" content="0;url=https://new.com/">')
        return httpx.Response(200, headers={"content-type": "text/html"},
                              text="<html><body>Coming Soon...</body></html>")

    async def go():
        async with _client(handler) as c:
            return (await fetch_chain(c, f"{B}/stub"), await fetch_chain(c, f"{B}/"))
    stub, home = asyncio.run(go())
    assert stub["hops"][0]["client_signal"] == "meta_refresh"
    assert "client_signal" not in home["hops"][0]


def test_validator_blocks_redirect_target_ssrf():
    def handler(req):
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data"})

    async def validator(url):
        if "169.254" in url:
            raise BlockedURL(url)

    async def go():
        async with _client(handler) as c:
            return await fetch_chain(c, f"{B}/x", validator=validator)
    r = asyncio.run(go())
    assert r["error_type"] == "ssrf_blocked" and len(r["hops"]) == 1
    assert analyze_result(r)["state"] == "unreachable"


def test_max_hops_means_max_redirects_followed():
    def handler(req):
        n = int(req.url.path.strip("/") or 0)
        if n < 3:
            return httpx.Response(301, headers={"location": f"/{n + 1}"})
        return httpx.Response(200, text="end")

    async def go(m):
        async with _client(handler) as c:
            return analyze_result(await fetch_chain(c, f"{B}/0", max_hops=m))
    assert asyncio.run(go(3))["state"] == "redirected"
    assert asyncio.run(go(2))["state"] == "too_many_redirects"
    ok = asyncio.run(go(0))                       # max_hops=0 still fetches the first URL
    assert ok["state"] == "too_many_redirects" and len(ok["hops"]) == 1


# ------------------------------------------------------------ report / payload
def test_loop_metadata_and_report_record():
    loop_raw = raw(f"{B}/l1", [hop(f"{B}/l1", 301, f"{B}/l2"),
                              hop(f"{B}/l2", 302, f"{B}/l1")])
    a = analyze_result(loop_raw)
    assert a["state"] == "loop"
    assert a["final_status"] is None
    assert a["last_hop_status"] == 302
    assert a["loop_target"] == f"{B}/l1"
    assert a["cycle"] == [f"{B}/l1", f"{B}/l2", f"{B}/l1"]
    assert a["stop_reason"] == "loop"

    rep = build_report("site.com", [loop_raw])
    assert rep["summary"]["loops"] == 1
    record = rep["summary"]["loop_records"][0]
    assert record["statuses"] == [301, 302]
    assert record["status_path"] == "301 -> 302"
    assert record["cycle"] == [f"{B}/l1", f"{B}/l2", f"{B}/l1"]
    loop_finding = next(f for f in rep["findings"] if f["code"] == "redirect_loop")
    assert "301" in loop_finding["evidence"] and "302" in loop_finding["evidence"]


def test_too_many_is_recorded_separately_from_loop():
    raw_result = raw(f"{B}/r0", [
        hop(f"{B}/r0", 301, f"{B}/r1"),
        hop(f"{B}/r1", 301, f"{B}/r2"),
        hop(f"{B}/r2", 301, f"{B}/r3"),
    ])
    a = analyze_result(raw_result)
    assert a["state"] == "too_many_redirects"
    assert a["is_loop"] is False
    assert a["redirect_count"] == 3
    assert a["last_hop_status"] == 301
    assert a["pending_target"] == f"{B}/r3"
    assert a["stop_reason"] == "max_hops"

    rep = build_report("site.com", [raw_result])
    assert rep["summary"]["too_many_redirects"] == 1
    assert rep["summary"]["loops"] == 0
    assert len(rep["summary"]["chains"]) == 1
    assert rep["summary"]["chains"][0]["state"] == "too_many_redirects"
    assert rep["summary"]["loop_records"] == []


def test_broken_chain_preserves_status_sequence():
    broken_raw = raw(f"{B}/a", [hop(f"{B}/a", 301, f"{B}/b"),
                               hop(f"{B}/b", 301, f"{B}/c"),
                               hop(f"{B}/c", 404)])
    rep = build_report("site.com", [broken_raw])
    record = rep["summary"]["chains"][0]
    assert record["statuses"] == [301, 301, 404]
    assert record["status_path"] == "301 -> 301 -> 404"
    assert record["final_status"] == 404
    assert any(f["code"] == "redirect_chain" and "301" in f["evidence"] and "404" in f["evidence"]
               for f in rep["findings"])


def test_latency_and_status_distribution_summary():
    rep = build_report("site.com", [
        raw(f"{B}/ok", [hop(f"{B}/ok", 200, latency_ms=10)]),
        raw(f"{B}/slow", [hop(f"{B}/slow", 301, f"{B}/slow2", latency_ms=900),
                          hop(f"{B}/slow2", 200, latency_ms=700)]),
        raw(f"{B}/loop", [hop(f"{B}/loop", 302, f"{B}/loop2", latency_ms=50),
                          hop(f"{B}/loop2", 302, f"{B}/loop", latency_ms=50)]),
        raw("https://nope.in/", [], "x", "timeout"),
    ])
    latency = rep["summary"]["latency"]
    assert latency["sample_count"] == 3
    assert latency["max_ms"] == 1600
    assert latency["min_ms"] == 10
    assert latency["timeout_count"] == 1
    assert latency["slow_urls"][0]["url"] == f"{B}/slow"
    assert latency["slow_urls"][0]["total_latency_ms"] == 1600

    dist = rep["summary"]["status_distribution"]
    assert sum(dist.values()) == 4
    assert dist["200"] == 2
    assert dist["302"] == 1
    assert dist["none"] == 1


def test_soft_404_finding_is_counted_and_triggered():
    soft = {
        "code": "soft_404", "severity": "medium", "status": "warning",
        "message": "Server returns 200 for a URL that cannot exist",
        "evidence": "https://site.com/missing -> 200",
        "target_url": "https://site.com/missing", "redirect_count": 0, "final_status": 200,
        "recommendation": {"fix": "Return a real 404", "where_to_fix": "server_config"},
    }
    rep = build_report("site.com", [raw(f"{B}/ok", [hop(f"{B}/ok", 200)])], [soft])
    assert rep["summary"]["soft_404"] == 1
    assert rep["summary"]["findings_count"] == 1
    assert "soft_404" in rep["summary"]["trigger_codes"]
    assert rep["overall_status"] == "warning"
    assert rep["severity"] == "medium"


def test_soft_404_multi_probe_and_fingerprint():
    # Baseline 404 returns a real 404 with a distinct body; probes return 200
    # with a body identical to the homepage -> soft_404.
    home_body = "<html><body>Home page content here</body></html>"

    def handler(request):
        url = str(request.url)
        if "not-found" in url or "probe-" in url:
            # soft-404: returns 200 with homepage body
            return httpx.Response(200, text=home_body, headers={"content-type": "text/html"})
        return httpx.Response(200, text="ok")

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        # Use AsyncClient via asyncio
        import asyncio

        async def run():
            async with httpx.AsyncClient(transport=transport) as ac:
                return await probe_soft_404(ac, "https://site.com", num_probes=2)

        findings = asyncio.run(run())

    assert len(findings) >= 1
    assert all(f["code"] == "soft_404" for f in findings)
    for f in findings:
        assert f["probe_count"] == 3  # 1 baseline + 2 probes
        assert f["soft_404_count"] >= 1

    # A genuine 404 (no soft-404) returns empty.
    def handler404(request):
        return httpx.Response(404, text="Not found")

    transport404 = httpx.MockTransport(handler404)

    async def run404():
        async with httpx.AsyncClient(transport=transport404) as ac:
            return await probe_soft_404(ac, "https://site.com", num_probes=2)

    assert asyncio.run(run404()) == []


def test_content_fingerprint_strips_dynamic_tokens():
    a = _content_fingerprint(b"<html>user 12345 at 2024-01-01 12:34:56 https://x.com/p/1</html>")
    b = _content_fingerprint(b"<html>user 99999 at 2025-02-02 11:11:11 https://y.com/q/2</html>")
    assert a == b and a != ""
    assert _content_fingerprint(b"") == hashlib.sha256(b"").hexdigest()[:16]
    assert _content_fingerprint(None) == ""
    assert _is_trivial_body(b"   ") is True
    assert _is_trivial_body(b"hello world content") is False


# ----------------------------------------------------------------- playwright converter + new findings
def _playwright_audit(**kwargs) -> RedirectAuditResult:
    hops = kwargs.pop("hops", [
        RedirectHop(url=B + "/old", status_code=301, redirect_type="http_3xx",
                    location_header=B + "/new"),
        RedirectHop(url=B + "/new", status_code=200, redirect_type="final"),
    ])
    return RedirectAuditResult(
        start_url=B + "/old",
        final_url=kwargs.get("final_url", B + "/new"),
        final_status=kwargs.get("final_status", 200),
        hops=hops,
        hop_count=kwargs.get("hop_count", 1),
        has_loop=kwargs.get("has_loop", False),
        is_chain=kwargs.get("is_chain", False),
        has_temporary_redirect=kwargs.get("has_temporary_redirect", False),
        has_client_side_redirect=kwargs.get("has_client_side_redirect", False),
        canonical_url=kwargs.get("canonical_url"),
        canonical_conflict=kwargs.get("canonical_conflict", False),
        is_noindex=kwargs.get("is_noindex", False),
        issues=kwargs.get("issues", []),
        robots_content=kwargs.get("robots_content", ""),
        client_navigations=kwargs.get("client_navigations", []),
    )


def test_playwright_audit_to_analyzed_shape():
    a = _playwright_audit(canonical_url=B + "/new", is_noindex=False, canonical_conflict=False)
    analyzed = playwright_audit_to_analyzed(a)
    assert analyzed["url"] == B + "/old"
    assert analyzed["state"] == "redirected"
    assert analyzed["redirect_count"] == 1
    assert analyzed["final_url"] == B + "/new"
    assert analyzed["final_status"] == 200
    assert analyzed["canonical"] == B + "/new"
    assert analyzed["is_noindex"] is False
    assert analyzed["canonical_conflict"] is False
    assert analyzed["has_client_side_redirect"] is False
    assert analyzed["hop_count"] == 1
    assert analyzed["is_chain"] is False
    assert analyzed["issues"] == []
    # hop kinds
    assert [h["kind"] for h in analyzed["hops"]] == ["http", None]


def test_playwright_audit_loop_and_client_redirect():
    a = _playwright_audit(
        hops=[
            RedirectHop(url=B + "/a", status_code=301, redirect_type="http_3xx", location_header=B + "/b"),
            RedirectHop(url=B + "/b", status_code=301, redirect_type="http_3xx", location_header=B + "/a"),
        ],
        hop_count=2,
        has_loop=True,
        is_chain=True,
        has_client_side_redirect=True,
    )
    analyzed = playwright_audit_to_analyzed(a)
    assert analyzed["is_loop"] is True
    assert analyzed["client_redirect"] == "confirmed"
    assert analyzed["has_client_side_redirect"] is True
    assert analyzed["has_temporary_redirect"] is False


def test_build_findings_canonical_conflict():
    a = analyze_result(raw(B + "/old", [
        hop(B + "/old", 301, B + "/new"),
        hop(B + "/new", 200, canonical=B + "/old"),
    ]))
    a["canonical"] = B + "/old"
    a["canonical_conflict"] = True
    codes = {f["code"] for f in build_findings(a)}
    assert "canonical_redirect_conflict" in codes


def test_build_findings_redirect_to_noindex():
    a = analyze_result(raw(B + "/old", [
        hop(B + "/old", 301, B + "/new"),
        hop(B + "/new", 200),
    ]))
    a["is_noindex"] = True
    codes = {f["code"] for f in build_findings(a)}
    assert "redirect_to_noindex" in codes


def test_build_findings_no_noindex_when_no_redirect():
    a = analyze_result(raw(B + "/clean", [hop(B + "/clean", 200)]))
    a["is_noindex"] = True
    codes = {f["code"] for f in build_findings(a)}
    assert "redirect_to_noindex" not in codes
