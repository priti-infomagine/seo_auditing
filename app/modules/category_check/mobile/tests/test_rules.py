"""
Unit tests for all 11 mobile rules — pass, warn, fail, not-evaluated and
boundary values. Pure in-memory; no network, no browser, no Redis.
"""
from __future__ import annotations

from app.modules.category_check.mobile.models import RawFetch, RenderedPage
from app.modules.category_check.mobile.rules.base import (
    STATUS_FAIL,
    STATUS_NOT_EVALUATED,
    STATUS_PASS,
    STATUS_WARN,
)
from app.modules.category_check.mobile.rules.checks import (
    ContentParityRule,
    FontLegibilityRule,
    HorizontalOverflowRule,
    InputFontSizeRule,
    IntrusiveOverlayRule,
    MobileRedirectRule,
    ResponsiveCssRule,
    TapTargetsRule,
    ViewportPresentRule,
    ViewportWidthRule,
    ViewportZoomRule,
)

STATUS_TO_RULE = None  # placeholder (not used)


def _rule_instance(rule_cls):
    return rule_cls()


def _sheet(url="https://example.com/a.css", content="", content_hash="h", media="", imported=False, width_query_count=0, evaluated=True, error=None):
    from app.modules.category_check.mobile.models import CssSheet
    return CssSheet(
        url=url,
        content_hash=content_hash,
        media=media,
        content=content,
        imported=imported,
        width_query_count=width_query_count,
        error=error,
        evaluated=evaluated,
    )


# ── Viewport present ───────────────────────────────────────────────────


class TestViewportPresent:
    def test_present_in_raw_html_pass(self, collected_data):
        rule = _rule_instance(ViewportPresentRule)
        data = collected_data(desktop=RawFetch(
            url="https://example.com/p", ua="d",
            html="<html><head><meta name='viewport' content='width=device-width'></head></html>",
        ))
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS

    def test_present_only_after_js_warn(self, collected_data):
        rule = _rule_instance(ViewportPresentRule)
        data = collected_data(
            desktop=RawFetch(url="https://example.com/p", ua="d", html="<html></html>"),
            rendered=RenderedPage(viewport_meta_raw="width=device-width, initial-scale=1"),
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_WARN

    def test_missing_fail(self, collected_data):
        rule = _rule_instance(ViewportPresentRule)
        data = collected_data(
            desktop=RawFetch(url="https://example.com/p", ua="d", html="<html></html>"),
            rendered=RenderedPage(),
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_FAIL

    def test_not_evaluated_when_both_unavailable(self, collected_data):
        rule = _rule_instance(ViewportPresentRule)
        data = collected_data(
            desktop=RawFetch(url="https://example.com/p", ua="d", evaluated=False, error="timeout"),
            rendered=RenderedPage(evaluated=False, error="crash"),
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_NOT_EVALUATED


# ── Viewport width ─────────────────────────────────────────────────────


class TestViewportWidth:
    def test_width_device_width_pass(self, collected_data):
        rule = _rule_instance(ViewportWidthRule)
        data = collected_data(
            rendered=RenderedPage(viewport_meta_raw="width=device-width, initial-scale=1")
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS

    def test_initial_scale_only_warn(self, collected_data):
        rule = _rule_instance(ViewportWidthRule)
        data = collected_data(
            rendered=RenderedPage(viewport_meta_raw="initial-scale=1")
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_WARN

    def test_fixed_pixel_width_fail(self, collected_data):
        rule = _rule_instance(ViewportWidthRule)
        data = collected_data(
            rendered=RenderedPage(viewport_meta_raw="width=320")
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_FAIL

    def test_multiple_tags_warn(self, collected_data):
        rule = _rule_instance(ViewportWidthRule)
        data = collected_data(
            desktop=RawFetch(
                url="https://example.com/p", ua="d",
                html="<meta name='viewport' content='width=device-width'><meta name='viewport' content='initial-scale=1'>",
            ),
            rendered=RenderedPage(viewport_meta_raw="width=device-width"),
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_WARN

    def test_not_evaluated_when_not_rendered(self, collected_data):
        rule = _rule_instance(ViewportWidthRule)
        data = collected_data(rendered=RenderedPage(evaluated=False, error="no browser"))
        res = rule.evaluate(data)
        assert res.status == STATUS_NOT_EVALUATED


# ── Viewport zoom ──────────────────────────────────────────────────────


class TestViewportZoom:
    def test_user_scalable_no_fail(self, collected_data):
        rule = _rule_instance(ViewportZoomRule)
        data = collected_data(
            rendered=RenderedPage(viewport_meta_raw="user-scalable=no")
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_FAIL

    def test_maximum_scale_under_5_fail(self, collected_data):
        rule = _rule_instance(ViewportZoomRule)
        data = collected_data(
            rendered=RenderedPage(viewport_meta_raw="maximum-scale=2.0")
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_FAIL

    def test_maximum_scale_5_pass(self, collected_data):
        rule = _rule_instance(ViewportZoomRule)
        data = collected_data(
            rendered=RenderedPage(viewport_meta_raw="maximum-scale=5.0")
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS

    def test_zoom_allowed_pass(self, collected_data):
        rule = _rule_instance(ViewportZoomRule)
        data = collected_data(
            rendered=RenderedPage(viewport_meta_raw="width=device-width")
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS


# ── Horizontal overflow ────────────────────────────────────────────────


class TestHorizontalOverflow:
    def test_overflow_fail(self, collected_data):
        rule = _rule_instance(HorizontalOverflowRule)
        data = collected_data(
            rendered=RenderedPage(
                scroll_width=400,
                device_width=360,
                overflowing=[
                    {"selector": "div#banner", "width": 400, "right": 400},
                ],
            )
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_FAIL
        assert len(res.details["offenders"]) == 1

    def test_no_overflow_pass(self, collected_data):
        rule = _rule_instance(HorizontalOverflowRule)
        data = collected_data(
            rendered=RenderedPage(scroll_width=360, device_width=360, overflowing=[])
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS

    def test_boundary_one_px_tolerance_pass(self, collected_data):
        rule = _rule_instance(HorizontalOverflowRule)
        data = collected_data(
            rendered=RenderedPage(scroll_width=361, device_width=360, overflowing=[])
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS

    def test_not_evaluated_when_not_rendered(self, collected_data):
        rule = _rule_instance(HorizontalOverflowRule)
        data = collected_data(rendered=RenderedPage(evaluated=False, error="x"))
        res = rule.evaluate(data)
        assert res.status == STATUS_NOT_EVALUATED


# ── Tap targets ────────────────────────────────────────────────────────


class TestTapTargets:
    def _target(self, selector, width, height, inline=False, x=0, y=0):
        return {
            "selector": selector,
            "rect": {"x": x, "y": y, "width": width, "height": height},
            "width": width,
            "height": height,
            "inline_in_sentence": inline,
            "undersized": width < 24 or height < 24,
        }

    def test_all_large_pass(self, collected_data):
        rule = _rule_instance(TapTargetsRule)
        data = collected_data(
            rendered=RenderedPage(tap_targets=[self._target("a", 48, 48)])
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS

    def test_advisory_24_to_47(self, collected_data):
        rule = _rule_instance(TapTargetsRule)
        data = collected_data(
            rendered=RenderedPage(tap_targets=[self._target("a", 30, 30)])
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS
        assert res.details["advisory_count"] >= 1

    def test_undersized_isolated_pass(self, collected_data):
        rule = _rule_instance(TapTargetsRule)
        # Undersized but far from any other target -> pass (no circle hit)
        data = collected_data(
            rendered=RenderedPage(tap_targets=[self._target("a", 16, 16, x=0, y=0)])
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS

    def test_undersized_overlap_fail(self, collected_data):
        rule = _rule_instance(TapTargetsRule)
        data = collected_data(
            rendered=RenderedPage(
                tap_targets=[
                    self._target("a#one", 16, 16, x=0, y=0),
                    self._target("button#two", 16, 16, x=10, y=0),  # circles overlap
                ]
            )
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_FAIL
        assert res.details["offender_count"] >= 1

    def test_inline_exception(self, collected_data):
        rule = _rule_instance(TapTargetsRule)
        data = collected_data(
            rendered=RenderedPage(
                tap_targets=[self._target("a", 16, 16, inline=True, x=0, y=0)]
            )
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS

    def test_not_evaluated_when_not_rendered(self, collected_data):
        rule = _rule_instance(TapTargetsRule)
        data = collected_data(rendered=RenderedPage(evaluated=False, error="x"))
        res = rule.evaluate(data)
        assert res.status == STATUS_NOT_EVALUATED


# ── Font legibility ────────────────────────────────────────────────────


class TestFontLegibility:
    def test_under_threshold_pass(self, collected_data):
        rule = _rule_instance(FontLegibilityRule)
        data = collected_data(
            rendered=RenderedPage(
                text_nodes=[{"font_size_px": 14.0, "char_count": 100}]
            )
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS

    def test_over_40_percent_warn(self, collected_data):
        rule = _rule_instance(FontLegibilityRule)
        # 50 chars at 10px (bad), 50 chars at 16px (good) -> 50% bad > 40%
        data = collected_data(
            rendered=RenderedPage(
                text_nodes=[
                    {"font_size_px": 10.0, "char_count": 50},
                    {"font_size_px": 16.0, "char_count": 50},
                ]
            )
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_WARN
        assert res.details["bad_ratio"] == 0.5

    def test_boundary_exactly_40_percent_pass(self, collected_data):
        rule = _rule_instance(FontLegibilityRule)
        data = collected_data(
            rendered=RenderedPage(
                text_nodes=[
                    {"font_size_px": 10.0, "char_count": 40},
                    {"font_size_px": 16.0, "char_count": 60},
                ]
            )
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS  # 40% is not > 40%

    def test_no_text_pass(self, collected_data):
        rule = _rule_instance(FontLegibilityRule)
        data = collected_data(rendered=RenderedPage(text_nodes=[]))
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS


# ── Input font size ────────────────────────────────────────────────────


class TestInputFontSize:
    def test_all_ge_16_pass(self, collected_data):
        rule = _rule_instance(InputFontSizeRule)
        data = collected_data(
            rendered=RenderedPage(form_fields=[16.0, 18.0])
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS

    def test_under_16_warn(self, collected_data):
        rule = _rule_instance(InputFontSizeRule)
        data = collected_data(
            rendered=RenderedPage(form_fields=[14.0, 16.0])
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_WARN
        assert res.details["small_field_count"] == 1

    def test_no_fields_pass(self, collected_data):
        rule = _rule_instance(InputFontSizeRule)
        data = collected_data(rendered=RenderedPage(form_fields=[]))
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS


# ── Intrusive overlay ──────────────────────────────────────────────────


class TestIntrusiveOverlay:
    def test_overlay_over_50_warn(self, collected_data):
        rule = _rule_instance(IntrusiveOverlayRule)
        data = collected_data(
            rendered=RenderedPage(
                overlays=[{"selector": "div.modal", "viewport_share": 0.8}]
            )
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_WARN
        assert res.details["heuristic"] is True

    def test_under_50_pass(self, collected_data):
        rule = _rule_instance(IntrusiveOverlayRule)
        data = collected_data(
            rendered=RenderedPage(
                overlays=[{"selector": "div.banner", "viewport_share": 0.2}]
            )
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS

    def test_boundary_exactly_50_pass(self, collected_data):
        rule = _rule_instance(IntrusiveOverlayRule)
        data = collected_data(
            rendered=RenderedPage(
                overlays=[{"selector": "div.x", "viewport_share": 0.5}]
            )
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS  # not > 50%


# ── Responsive CSS ─────────────────────────────────────────────────────


class TestResponsiveCss:
    def test_has_width_query_pass(self, collected_data):
        rule = _rule_instance(ResponsiveCssRule)
        css = "@media (min-width: 768px) { .a {} }"
        data = collected_data(css_sheets=[_sheet("https://example.com/a.css", css)])
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS

    def test_no_width_query_warn(self, collected_data):
        rule = _rule_instance(ResponsiveCssRule)
        css = "a { color: red; }"
        data = collected_data(css_sheets=[_sheet("https://example.com/a.css", css)])
        res = rule.evaluate(data)
        assert res.status == STATUS_WARN
        assert res.details["informational"] is True

    def test_print_query_not_counted(self, collected_data):
        rule = _rule_instance(ResponsiveCssRule)
        css = "@media print { .a {} }"
        data = collected_data(css_sheets=[_sheet("https://example.com/a.css", css)])
        res = rule.evaluate(data)
        assert res.status == STATUS_WARN  # print doesn't count -> no width queries


# ── Mobile redirect ────────────────────────────────────────────────────


class TestMobileRedirect:
    def test_same_url_pass(self, collected_data):
        rule = _rule_instance(MobileRedirectRule)
        data = collected_data(
            desktop=RawFetch(url="https://example.com/p", ua="d", final_url="https://example.com/p", status_code=200),
            mobile=RawFetch(url="https://example.com/p", ua="m", final_url="https://example.com/p", status_code=200),
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS

    def test_separate_mobile_url_info(self, collected_data):
        rule = _rule_instance(MobileRedirectRule)
        data = collected_data(
            desktop=RawFetch(url="https://example.com/p", ua="d", final_url="https://example.com/p", status_code=200),
            mobile=RawFetch(url="https://m.example.com/p", ua="m", final_url="https://m.example.com/p", status_code=200),
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_WARN
        assert res.details["separate_mobile_url"] is True

    def test_deep_to_homepage_fail(self, collected_data):
        rule = _rule_instance(MobileRedirectRule)
        data = collected_data(
            desktop=RawFetch(url="https://example.com/deep", ua="d", final_url="https://example.com/deep", status_code=200),
            mobile=RawFetch(url="https://example.org/", ua="m", final_url="https://example.org/", status_code=200),
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_FAIL
        assert res.details["homepage_redirect"] is True

    def test_status_differs_fail(self, collected_data):
        rule = _rule_instance(MobileRedirectRule)
        data = collected_data(
            desktop=RawFetch(url="https://example.com/p", ua="d", final_url="https://example.com/p", status_code=200),
            mobile=RawFetch(url="https://example.org/p", ua="m", final_url="https://example.org/p", status_code=404),
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_FAIL


# ── Content parity ─────────────────────────────────────────────────────


class TestContentParity:
    def test_equivalent_pass(self, collected_data):
        rule = _rule_instance(ContentParityRule)
        desktop_html = (
            "<html><head><title>T</title>"
            "<meta name='description' content='D'><meta name='robots' content='index,follow'>"
            "<link rel='canonical' href='https://example.com/p'>"
            "</head><body><h1>H1</h1>"
            "<p>Some content text here for word count testing purposes.</p>"
            "<a href='/page-two'>link</a>"
            "</body></html>"
        )
        data = collected_data(
            desktop=RawFetch(url="https://example.com/p", ua="d", html=desktop_html, final_url="https://example.com/p"),
            mobile=RawFetch(url="https://example.com/p", ua="m", html=desktop_html, final_url="https://example.com/p"),
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_PASS

    def test_robots_noindex_mobile_only_fail(self, collected_data):
        rule = _rule_instance(ContentParityRule)
        base = "<html><head><title>T</title><meta name='description' content='D'><link rel='canonical' href='https://example.com/p'></head><body><h1>H</h1><p>content text here for word count testing purposes.</p><a href='/x'>l</a></body></html>"
        mobile_noindex = base.replace("<meta name='description'", "<meta name='robots' content='noindex'><meta name='description'")
        data = collected_data(
            desktop=RawFetch(url="https://example.com/p", ua="d", html=base, final_url="https://example.com/p"),
            mobile=RawFetch(url="https://example.com/p", ua="m", html=mobile_noindex, final_url="https://example.com/p"),
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_FAIL

    def test_js_shell_not_evaluated(self, collected_data):
        rule = _rule_instance(ContentParityRule)
        data = collected_data(
            desktop=RawFetch(url="https://example.com/p", ua="d", html="<html><body><script>x</script></body></html>"),
            mobile=RawFetch(url="https://example.com/p", ua="m", html="<html><body></body></html>"),
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_NOT_EVALUATED

    def test_not_evaluated_when_fetch_failed(self, collected_data):
        rule = _rule_instance(ContentParityRule)
        data = collected_data(
            desktop=RawFetch(url="https://example.com/p", ua="d", evaluated=False, error="timeout"),
            mobile=RawFetch(url="https://example.com/p", ua="m", html="<html></html>"),
        )
        res = rule.evaluate(data)
        assert res.status == STATUS_NOT_EVALUATED
