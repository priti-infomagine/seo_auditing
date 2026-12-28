"""
Site aggregator tests — per-rule aggregates, grouping, viewport variants,
top fixes, site score, coverage, partial-coverage labelling.
"""
from __future__ import annotations

from app.modules.category_check.mobile.aggregator import aggregate_site


def _page_result(url, score, rule_results):
    return {
        "url": url,
        "page_id": f"audit:{url}",
        "status": "completed",
        "page_score": score,
        "evaluated_count": len(rule_results),
        "total_count": len(rule_results),
        "rule_results": rule_results,
    }


def _result(rule_id, rule_name, status, score=None, details=None):
    return {
        "rule_id": rule_id,
        "rule_name": rule_name,
        "status": status,
        "score": score,
        "message": f"{rule_id} result",
        "details": details or {},
    }


def test_per_rule_aggregates_and_coverage():
    pages = [
        _page_result(
            "https://example.com/a",
            1.0,
            [_result("viewport_present", "Viewport Present", "pass", 1.0)],
        ),
        _page_result(
            "https://example.com/b",
            0.0,
            [_result("viewport_present", "Viewport Present", "fail", 0.0)],
        ),
        _page_result(
            "https://example.com/c",
            0.5,
            [_result("viewport_present", "Viewport Present", "warn", 0.5)],
        ),
    ]
    summary = aggregate_site(pages, total_pages=3, start_url="https://example.com/")
    assert summary.total_pages == 3
    assert summary.evaluated_pages == 3
    assert summary.coverage == 1.0
    assert summary.coverage_label == "complete"
    stat = summary.rule_aggregates["viewport_present"]
    assert stat["pass"] == 1
    assert stat["fail"] == 1
    assert stat["warn"] == 1
    assert stat["percent_pass"] == 33.3


def test_partial_coverage_below_80():
    pages = [
        _page_result("https://example.com/a", 1.0, [_result("viewport_present", "Viewport Present", "pass", 1.0)]),
    ]
    summary = aggregate_site(pages, total_pages=5, start_url="https://example.com/")
    assert summary.evaluated_pages == 1
    assert summary.coverage == 0.2
    assert summary.coverage_label == "partial"


def test_grouping_identical_selector_issues():
    pages = [
        _page_result(
            "https://example.com/a",
            0.0,
            [
                _result(
                    "tap_targets",
                    "Tap Targets",
                    "fail",
                    0.0,
                    {"offenders": [{"selector": "button#submit"}]},
                )
            ],
        ),
        _page_result(
            "https://example.com/b",
            0.0,
            [
                _result(
                    "tap_targets",
                    "Tap Targets",
                    "fail",
                    0.0,
                    {"offenders": [{"selector": "button#submit"}]},
                )
            ],
        ),
    ]
    summary = aggregate_site(pages, total_pages=2, start_url="https://example.com/")
    groups = summary.issue_groups
    assert len(groups) == 1
    assert groups[0].rule_id == "tap_targets"
    assert groups[0].page_count == 2
    assert set(groups[0].pages) == {"https://example.com/a", "https://example.com/b"}


def test_grouping_stylesheet_hash():
    pages = [
        _page_result(
            "https://example.com/a",
            0.5,
            [
                _result(
                    "responsive_css",
                    "Responsive CSS",
                    "warn",
                    0.5,
                    {"sheets": [{"content_hash": "abc123"}]},
                )
            ],
        ),
    ]
    summary = aggregate_site(pages, total_pages=1, start_url="https://example.com/")
    groups = summary.issue_groups
    assert len(groups) == 1
    assert "stylesheet" in groups[0].signature


def test_viewport_variants():
    pages = [
        _page_result(
            "https://example.com/a",
            1.0,
            [_result("viewport_width", "Viewport Width", "pass", 1.0, {"viewport_meta": "width=device-width"})],
        ),
        _page_result(
            "https://example.com/b",
            0.0,
            [_result("viewport_width", "Viewport Width", "fail", 0.0, {"viewport_meta": "width=320"})],
        ),
    ]
    summary = aggregate_site(pages, total_pages=2, start_url="https://example.com/")
    assert len(summary.viewport_variants) == 2  # two different values


def test_top_fixes_ordered_by_severity_x_pages():
    pages = [
        _page_result(
            "https://example.com/a",
            0.0,
            [_result("viewport_zoom", "Viewport Zoom", "fail", 0.0)],
        ),
        _page_result(
            "https://example.com/b",
            0.0,
            [_result("viewport_zoom", "Viewport Zoom", "fail", 0.0)],
        ),
        _page_result(
            "https://example.com/c",
            1.0,
            [_result("font_legibility", "Font Legibility", "warn", 0.5)],
        ),
    ]
    summary = aggregate_site(pages, total_pages=3, start_url="https://example.com/")
    fixes = summary.top_fixes
    assert len(fixes) >= 1
    # viewport_zoom (critical x 2 pages = 6) before font_legibility (warning x 1 = 2)
    assert fixes[0].rule_id == "viewport_zoom"


def test_site_level_separate_mobile_and_dynamic_serving():
    pages = [
        _page_result(
            "https://example.com/a",
            0.5,
            [
                _result(
                    "mobile_redirect",
                    "Mobile Redirect",
                    "warn",
                    0.5,
                    {"separate_mobile_url": True, "desktop_url": "https://example.com/a", "mobile_url": "https://m.example.com/a"},
                ),
                _result(
                    "content_parity",
                    "Content Parity",
                    "warn",
                    0.5,
                    {"vary": "User-Agent"},
                ),
            ],
        ),
    ]
    summary = aggregate_site(pages, total_pages=1, start_url="https://example.com/")
    assert summary.separate_mobile_site is True
    assert summary.dynamic_serving is True
    types = {f["type"] for f in summary.site_level_findings}
    assert "separate_mobile_site" in types
    assert "dynamic_serving" in types


def test_exactly_once_shape():
    """aggregate_site is deterministic / idempotent when called twice."""
    pages = [
        _page_result("https://example.com/a", 1.0, [_result("viewport_present", "Viewport Present", "pass", 1.0)]),
    ]
    s1 = aggregate_site(pages, total_pages=1, start_url="https://example.com/")
    s2 = aggregate_site(pages, total_pages=1, start_url="https://example.com/")
    assert s1.coverage == s2.coverage
