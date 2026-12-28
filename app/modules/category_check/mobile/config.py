"""
MobileConfig — self-contained configuration for the mobile audit pipeline.

Mirrors CoreSEOConfig but is scoped to mobile-friendly checks. Built from
``settings`` / a mapping with fallbacks to the defaults in
``mobile.constants``. All thresholds, viewport, and caps live here so they
can be overridden per audit and are stored with results under
``ruleset_version``.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.core.config import settings

from .constants import (
    DEFAULT_BROWSER_CONCURRENCY,
    DEFAULT_DEVICE_HEIGHT,
    DEFAULT_DEVICE_SCALE_FACTOR,
    DEFAULT_DEVICE_WIDTH,
    DEFAULT_HAS_TOUCH,
    DEFAULT_IS_MOBILE,
    DEFAULT_MAX_CSS_COUNT,
    DEFAULT_MAX_CSS_SIZE,
    DEFAULT_MAX_CSS_TOTAL_BYTES,
    DEFAULT_MAX_DOM_NODES,
    DEFAULT_MAX_HTML_SIZE,
    DEFAULT_MAX_PAGES_PER_BROWSER,
    DEFAULT_MAX_REQUESTS_PER_PAGE,
    DEFAULT_MAX_REDIRECTS,
    DEFAULT_PAGE_DEADLINE_SECONDS,
    DEFAULT_PER_HOST_CONCURRENCY,
    DEFAULT_PER_HOST_DELAY_MS,
    DEFAULT_SCROLL_STEP_MS,
    DEFAULT_SCROLL_STEPS,
    DEFAULT_SETTLE_SECONDS,
    DESKTOP_USER_AGENT,
    FONT_LEGIBILITY_BAD_RATIO,
    FONT_LEGIBILITY_MIN_PX,
    HORIZONTAL_OVERLAY_TOLERANCE_PX,
    INPUT_FONT_SIZE_MIN_PX,
    OVERLAY_VIEWPORT_SHARE_LIMIT,
    PARITY_WORD_LINK_DELTA,
    RULESET_VERSION,
    SITE_SCORE_PARTIAL_COVERAGE,
    SMARTPHONE_USER_AGENT,
    TAP_TARGET_ADVISORY_MAX_PX,
    TAP_TARGET_MIN_PX,
    ZOOM_MAXIMUM_SCALE_MIN,
)


@dataclass
class MobileConfig:
    """Configuration for the mobile-friendly audit pipeline."""

    ruleset_version: str = RULESET_VERSION

    # ── Network ────────────────────────────────────────────────────────
    max_redirects: int = DEFAULT_MAX_REDIRECTS
    max_requests_per_page: int = DEFAULT_MAX_REQUESTS_PER_PAGE
    max_html_size: int = DEFAULT_MAX_HTML_SIZE
    request_timeout: float = 30.0

    # ── CSS limits ─────────────────────────────────────────────────────
    max_css_size: int = DEFAULT_MAX_CSS_SIZE
    max_css_count: int = DEFAULT_MAX_CSS_COUNT
    max_css_total_bytes: int = DEFAULT_MAX_CSS_TOTAL_BYTES

    # ── Device / rendering ─────────────────────────────────────────────
    device_width: int = DEFAULT_DEVICE_WIDTH
    device_height: int = DEFAULT_DEVICE_HEIGHT
    device_scale_factor: int = DEFAULT_DEVICE_SCALE_FACTOR
    is_mobile: bool = DEFAULT_IS_MOBILE
    has_touch: bool = DEFAULT_HAS_TOUCH
    smartphone_user_agent: str = SMARTPHONE_USER_AGENT
    desktop_user_agent: str = DESKTOP_USER_AGENT
    page_deadline_seconds: float = DEFAULT_PAGE_DEADLINE_SECONDS
    settle_seconds: float = DEFAULT_SETTLE_SECONDS
    scroll_steps: int = DEFAULT_SCROLL_STEPS
    scroll_step_ms: int = DEFAULT_SCROLL_STEP_MS
    max_dom_nodes: int = DEFAULT_MAX_DOM_NODES

    # ── Rule thresholds ────────────────────────────────────────────────
    font_legibility_min_px: float = FONT_LEGIBILITY_MIN_PX
    font_legibility_bad_ratio: float = FONT_LEGIBILITY_BAD_RATIO
    input_font_size_min_px: float = INPUT_FONT_SIZE_MIN_PX
    tap_target_min_px: int = TAP_TARGET_MIN_PX
    tap_target_advisory_max_px: int = TAP_TARGET_ADVISORY_MAX_PX
    overlay_viewport_share_limit: float = OVERLAY_VIEWPORT_SHARE_LIMIT
    zoom_maximum_scale_min: float = ZOOM_MAXIMUM_SCALE_MIN
    horizontal_overflow_tolerance_px: int = HORIZONTAL_OVERLAY_TOLERANCE_PX
    parity_word_link_delta: float = PARITY_WORD_LINK_DELTA

    # ── Concurrency / browser lifecycle ────────────────────────────────
    browser_concurrency: int = DEFAULT_BROWSER_CONCURRENCY
    max_pages_per_browser: int = DEFAULT_MAX_PAGES_PER_BROWSER
    per_host_concurrency: int = DEFAULT_PER_HOST_CONCURRENCY
    per_host_delay_ms: int = DEFAULT_PER_HOST_DELAY_MS

    # ── Site scoring ───────────────────────────────────────────────────
    site_score_partial_coverage: float = SITE_SCORE_PARTIAL_COVERAGE
    respect_robots: bool = True
    ssrf_protection: bool = True

    def validate(self) -> None:
        """Validate configuration values."""
        assert self.max_redirects >= 0, "max_redirects must be >= 0"
        assert self.max_requests_per_page > 0, "max_requests_per_page must be > 0"
        assert self.max_html_size > 0, "max_html_size must be > 0"
        assert self.max_css_size > 0, "max_css_size must be > 0"
        assert self.max_css_count > 0, "max_css_count must be > 0"
        assert self.max_css_total_bytes > 0, "max_css_total_bytes must be > 0"
        assert self.device_width > 0, "device_width must be > 0"
        assert self.device_height > 0, "device_height must be > 0"
        assert self.page_deadline_seconds > 0, "page_deadline_seconds must be > 0"
        assert self.settle_seconds >= 0, "settle_seconds must be >= 0"
        assert self.scroll_steps > 0, "scroll_steps must be > 0"
        assert self.tap_target_min_px > 0, "tap_target_min_px must be > 0"
        assert 0.0 < self.font_legibility_bad_ratio <= 1.0
        assert 0.0 < self.overlay_viewport_share_limit <= 1.0
        assert 0.0 < self.site_score_partial_coverage <= 1.0

    @classmethod
    def from_dict(cls, data: dict | None) -> MobileConfig:
        """Construct MobileConfig from a dictionary with fallbacks to settings/defaults."""
        if not data:
            return cls()

        config = cls(
            ruleset_version=data.get("ruleset_version", RULESET_VERSION),
            max_redirects=int(data.get("max_redirects", DEFAULT_MAX_REDIRECTS)),
            max_requests_per_page=int(
                data.get("max_requests_per_page", DEFAULT_MAX_REQUESTS_PER_PAGE)
            ),
            max_html_size=int(data.get("max_html_size", DEFAULT_MAX_HTML_SIZE)),
            request_timeout=float(
                data.get("request_timeout", getattr(settings, "REQUEST_TIMEOUT", 30.0))
            ),
            max_css_size=int(data.get("max_css_size", DEFAULT_MAX_CSS_SIZE)),
            max_css_count=int(data.get("max_css_count", DEFAULT_MAX_CSS_COUNT)),
            max_css_total_bytes=int(
                data.get("max_css_total_bytes", DEFAULT_MAX_CSS_TOTAL_BYTES)
            ),
            device_width=int(data.get("device_width", DEFAULT_DEVICE_WIDTH)),
            device_height=int(data.get("device_height", DEFAULT_DEVICE_HEIGHT)),
            device_scale_factor=int(
                data.get("device_scale_factor", DEFAULT_DEVICE_SCALE_FACTOR)
            ),
            is_mobile=bool(data.get("is_mobile", DEFAULT_IS_MOBILE)),
            has_touch=bool(data.get("has_touch", DEFAULT_HAS_TOUCH)),
            smartphone_user_agent=data.get(
                "smartphone_user_agent", SMARTPHONE_USER_AGENT
            ),
            desktop_user_agent=data.get(
                "desktop_user_agent", DESKTOP_USER_AGENT
            ),
            page_deadline_seconds=float(
                data.get("page_deadline_seconds", DEFAULT_PAGE_DEADLINE_SECONDS)
            ),
            settle_seconds=float(data.get("settle_seconds", DEFAULT_SETTLE_SECONDS)),
            scroll_steps=int(data.get("scroll_steps", DEFAULT_SCROLL_STEPS)),
            scroll_step_ms=int(data.get("scroll_step_ms", DEFAULT_SCROLL_STEP_MS)),
            max_dom_nodes=int(data.get("max_dom_nodes", DEFAULT_MAX_DOM_NODES)),
            font_legibility_min_px=float(
                data.get("font_legibility_min_px", FONT_LEGIBILITY_MIN_PX)
            ),
            font_legibility_bad_ratio=float(
                data.get("font_legibility_bad_ratio", FONT_LEGIBILITY_BAD_RATIO)
            ),
            input_font_size_min_px=float(
                data.get("input_font_size_min_px", INPUT_FONT_SIZE_MIN_PX)
            ),
            tap_target_min_px=int(data.get("tap_target_min_px", TAP_TARGET_MIN_PX)),
            tap_target_advisory_max_px=int(
                data.get("tap_target_advisory_max_px", TAP_TARGET_ADVISORY_MAX_PX)
            ),
            overlay_viewport_share_limit=float(
                data.get("overlay_viewport_share_limit", OVERLAY_VIEWPORT_SHARE_LIMIT)
            ),
            zoom_maximum_scale_min=float(
                data.get("zoom_maximum_scale_min", ZOOM_MAXIMUM_SCALE_MIN)
            ),
            horizontal_overflow_tolerance_px=int(
                data.get(
                    "horizontal_overflow_tolerance_px",
                    HORIZONTAL_OVERLAY_TOLERANCE_PX,
                )
            ),
            parity_word_link_delta=float(
                data.get("parity_word_link_delta", PARITY_WORD_LINK_DELTA)
            ),
            browser_concurrency=int(
                data.get("browser_concurrency", DEFAULT_BROWSER_CONCURRENCY)
            ),
            max_pages_per_browser=int(
                data.get("max_pages_per_browser", DEFAULT_MAX_PAGES_PER_BROWSER)
            ),
            per_host_concurrency=int(
                data.get("per_host_concurrency", DEFAULT_PER_HOST_CONCURRENCY)
            ),
            per_host_delay_ms=int(
                data.get("per_host_delay_ms", DEFAULT_PER_HOST_DELAY_MS)
            ),
            site_score_partial_coverage=float(
                data.get("site_score_partial_coverage", SITE_SCORE_PARTIAL_COVERAGE)
            ),
            respect_robots=bool(data.get("respect_robots", True)),
            ssrf_protection=bool(data.get("ssrf_protection", True)),
        )
        config.validate()
        return config


__all__ = ["MobileConfig"]
