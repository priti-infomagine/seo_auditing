"""
Mobile-friendly rule implementations.

Each rule subclasses :class:`MobileBaseRule` and implements
``evaluate(data: CollectedData) -> MobileRuleResult``. Rules are pure
functions over collected data: they never perform I/O.

A fetch, render, or parse failure is reported as ``not_evaluated`` with a
reason, never as a pass or a fail, and is excluded from scoring.

Each result's ``details`` holds measured values, thresholds, the data
source (``raw``, ``rendered``, ``css``), up to 10 offending selectors, and
a fix suggestion.
"""
from __future__ import annotations

from typing import Any

from app.core.logger import logger

from ..analysers.css_queries import analyse_width_queries
from ..analysers.parity import (
    extract_signals,
    normalize_whitespace,
    parity_delta,
    robots_blocks_indexing,
    values_match,
)
from ..analysers.viewport import (
    count_viewport_tags,
    has_fixed_pixel_width,
    has_width_device_width,
    initial_scale_only,
    parse_viewport,
    zoom_disallowed,
)
from ..constants import (
    DEFAULT_DEVICE_WIDTH,
    FONT_LEGIBILITY_BAD_RATIO,
    FONT_LEGIBILITY_MIN_PX,
    HORIZONTAL_OVERLAY_TOLERANCE_PX,
    INPUT_FONT_SIZE_MIN_PX,
    OVERLAY_VIEWPORT_SHARE_LIMIT,
    PARITY_WORD_LINK_DELTA,
    RULESET_VERSION,
    TAP_TARGET_ADVISORY_MAX_PX,
    TAP_TARGET_MIN_PX,
    ZOOM_MAXIMUM_SCALE_MIN,
)
from ..models import CollectedData
from .base import (
    STATUS_FAIL,
    STATUS_NOT_EVALUATED,
    STATUS_PASS,
    STATUS_WARN,
    MobileBaseRule,
)

_MAX_OFFENDERS = 10


def _offenders(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return items[:_MAX_OFFENDERS]


def _selector_of(target: dict[str, Any]) -> str:
    return str(target.get("selector", ""))


# ── Viewport ───────────────────────────────────────────────────────────


class ViewportPresentRule(MobileBaseRule):
    """viewport_present — viewport meta tag present in raw or rendered HTML."""

    rule_id = "viewport_present"
    rule_name = "Viewport Present"
    severity = "critical"

    def evaluate(self, data: CollectedData) -> Any:
        raw_html = data.desktop.html or ""
        rendered_vp = data.rendered.viewport_meta_raw or ""
        source = "raw"
        raw_count = count_viewport_tags(raw_html)

        if not data.desktop.evaluated and not data.rendered.evaluated:
            return self._not_evaluated(
                "raw HTML and rendered page both unavailable", source="raw"
            )

        if raw_count > 0:
            return self._passed(
                f"Viewport meta tag present in raw HTML ({raw_count} tag(s))",
                details={
                    "source": "raw",
                    "ruleset_version": RULESET_VERSION,
                    "viewport_tags_raw": raw_count,
                    "fix": "Keep the viewport meta tag in the raw HTML so it is present before JavaScript runs.",
                },
            )

        if rendered_vp:
            return self._warned(
                "Viewport meta tag only present after JavaScript execution",
                details={
                    "source": "rendered",
                    "ruleset_version": RULESET_VERSION,
                    "viewport_tags_raw": 0,
                    "viewport_meta_rendered": rendered_vp,
                    "fix": "Move the viewport meta tag into the raw HTML so it is available before JavaScript runs.",
                },
            )

        return self._failed(
            "No viewport meta tag found in raw HTML or rendered DOM",
            details={
                "source": "raw",
                "ruleset_version": RULESET_VERSION,
                "viewport_tags_raw": 0,
                "fix": "Add <meta name='viewport' content='width=device-width, initial-scale=1'> to the page <head>.",
            },
        )


class ViewportWidthRule(MobileBaseRule):
    """viewport_width — viewport width value.

    width=device-width: pass. Only initial-scale=1: warn. Fixed pixel
    width: fail. Multiple tags: warn.
    """

    rule_id = "viewport_width"
    rule_name = "Viewport Width"
    severity = "critical"

    def evaluate(self, data: CollectedData) -> Any:
        if not data.rendered.evaluated:
            return self._not_evaluated(
                "rendered page unavailable", source="rendered"
            )

        source = "rendered"
        raw_html = data.desktop.html or ""
        tag_count = count_viewport_tags(raw_html)
        rendered_vp = data.rendered.viewport_meta_raw or ""

        props = parse_viewport(rendered_vp) or parse_viewport(
            self._viewport_from_raw(raw_html)
        )

        details: dict[str, Any] = {
            "source": source,
            "ruleset_version": RULESET_VERSION,
            "viewport_tags_raw": tag_count,
            "viewport_meta": rendered_vp,
            "parsed": props,
            "fix": "Use <meta name='viewport' content='width=device-width, initial-scale=1'>.",
        }

        if tag_count > 1:
            return self._warned(
                f"Multiple viewport meta tags ({tag_count}) — behavior is unpredictable",
                details={**details, "multiple_tags": True},
            )

        if has_width_device_width(props):
            return self._passed(
                "Viewport uses width=device-width",
                details=details,
            )

        if has_fixed_pixel_width(props):
            return self._failed(
                "Viewport uses a fixed pixel width instead of device-width",
                details={**details, "fixed_width": True},
            )

        if initial_scale_only(props):
            return self._warned(
                "Viewport sets initial-scale but not width=device-width",
                details={**details, "initial_scale_only": True},
            )

        return self._passed(
            "Viewport width acceptable",
            details=details,
        )

    @staticmethod
    def _viewport_from_raw(html: str) -> str:
        import re

        match = re.search(
            r"<meta[^>]+name\s*=\s*[\"']?viewport[\"']?[^>]+content\s*=\s*[\"']([^\"']*)[\"']",
            html or "",
            re.IGNORECASE,
        )
        return match.group(1) if match else ""


class ViewportZoomRule(MobileBaseRule):
    """viewport_zoom — user-scalable=no or maximum-scale < 5: fail."""

    rule_id = "viewport_zoom"
    rule_name = "Viewport Zoom"
    severity = "critical"

    def evaluate(self, data: CollectedData) -> Any:
        if not data.rendered.evaluated:
            return self._not_evaluated("rendered page unavailable", source="rendered")

        source = "rendered"
        rendered_vp = data.rendered.viewport_meta_raw or ""
        props = parse_viewport(rendered_vp)
        details = {
            "source": source,
            "ruleset_version": RULESET_VERSION,
            "viewport_meta": rendered_vp,
            "parsed": props,
            "maximum_scale_min": ZOOM_MAXIMUM_SCALE_MIN,
            "fix": "Allow user scaling: use user-scalable=yes and maximum-scale>=5 (or omit both).",
        }

        if zoom_disallowed(props):
            return self._failed(
                "Viewport disables zooming (user-scalable=no or maximum-scale < 5)",
                details={**details, "zoom_blocked": True},
            )

        return self._passed("Viewport allows zooming", details=details)


# ── Layout / overflow ──────────────────────────────────────────────────


class HorizontalOverflowRule(MobileBaseRule):
    """horizontal_overflow — scrollWidth vs device width.

    scrollWidth > device width + 1px: fail, list top offenders.
    Content clipped by overflow-x:hidden: warn.
    """

    rule_id = "horizontal_overflow"
    rule_name = "Horizontal Overflow"
    severity = "critical"

    def evaluate(self, data: CollectedData) -> Any:
        if not data.rendered.evaluated:
            return self._not_evaluated("rendered page unavailable", source="rendered")

        source = "rendered"
        scroll_width = float(data.rendered.scroll_width or 0)
        device_width = float(data.rendered.device_width or DEFAULT_DEVICE_WIDTH)
        tolerance = HORIZONTAL_OVERLAY_TOLERANCE_PX
        overflowing = data.rendered.overflowing or []
        details = {
            "source": source,
            "ruleset_version": RULESET_VERSION,
            "scroll_width": scroll_width,
            "device_width": device_width,
            "tolerance_px": tolerance,
            "offenders": _offenders(overflowing),
            "offender_count": len(overflowing),
            "fix": "Use max-width:100%, responsive units, or avoid fixed widths wider than the viewport.",
        }

        if scroll_width > device_width + tolerance:
            return self._failed(
                f"Page overflows horizontally ({scroll_width:.0f}px > {device_width:.0f}px + {tolerance}px)",
                details={**details, "overflow": True},
            )

        if overflowing:
            return self._warned(
                "Elements near the viewport edge may overflow on some screens",
                details={**details, "edge_cases": True},
            )

        return self._passed(
            "No horizontal overflow detected",
            details=details,
        )


# ── Tap targets ────────────────────────────────────────────────────────


class TapTargetsRule(MobileBaseRule):
    """tap_targets — WCAG 2.2 SC 2.5.8 touch-target sizing.

    Under 24x24 CSS px whose 24px-diameter circle hits another target or
    another undersized target's circle: fail. Respect the inline
    exception. 24 to 47px: pass with advisory in details.
    """

    rule_id = "tap_targets"
    rule_name = "Tap Targets"
    severity = "warning"

    def evaluate(self, data: CollectedData) -> Any:
        if not data.rendered.evaluated:
            return self._not_evaluated("rendered page unavailable", source="rendered")

        source = "rendered"
        min_px = TAP_TARGET_MIN_PX
        advisory_max = TAP_TARGET_ADVISORY_MAX_PX
        targets = data.rendered.tap_targets or []
        details = {
            "source": source,
            "ruleset_version": RULESET_VERSION,
            "tap_target_min_px": min_px,
            "tap_target_advisory_max_px": advisory_max,
            "total_targets": len(targets),
            "fix": "Make touch targets at least 24x24 CSS pixels, or space them so a 24px circle centered on each does not overlap another target.",
        }

        offending: list[dict[str, Any]] = []
        advisory_targets: list[str] = []

        for t in targets:
            if t.get("inline_in_sentence"):
                continue  # inline-in-sentence exception
            width = float(t.get("width", 0) or 0)
            height = float(t.get("height", 0) or 0)
            if min_px <= width <= advisory_max or min_px <= height <= advisory_max:
                advisory_targets.append(_selector_of(t))
            if width < min_px or height < min_px:
                # 24px-diameter circle → radius 12px centered on target.
                cx = float(t.get("rect", {}).get("x", 0)) + width / 2.0
                cy = float(t.get("rect", {}).get("y", 0)) + height / 2.0
                hits = False
                for other in targets:
                    if other is t:
                        continue
                    ox = float(other.get("rect", {}).get("x", 0)) + float(other.get("width", 0) or 0) / 2.0
                    oy = float(other.get("rect", {}).get("y", 0)) + float(other.get("height", 0) or 0) / 2.0
                    dist = ((cx - ox) ** 2 + (cy - oy) ** 2) ** 0.5
                    if dist < 24.0:  # circles of radius 12 overlap
                        hits = True
                        break
                if hits:
                    offending.append(t)

        if offending:
            return self._failed(
                f"{len(offending)} touch target(s) under {min_px}px with overlapping 24px spacing circle",
                details={
                    **details,
                    "offenders": _offenders(offending),
                    "offender_count": len(offending),
                    "advisory_targets": advisory_targets[:_MAX_OFFENDERS],
                },
            )

        if advisory_targets:
            return self._passed(
                f"All targets meet {min_px}px minimum; {len(advisory_targets)} in the 24–47px advisory range",
                details={
                    **details,
                    "advisory_targets": advisory_targets[:_MAX_OFFENDERS],
                    "advisory_count": len(advisory_targets),
                },
            )

        return self._passed(
            f"All touch targets are at least {min_px}x{min_px}px",
            details=details,
        )


# ── Typography ─────────────────────────────────────────────────────────


class FontLegibilityRule(MobileBaseRule):
    """font_legibility — >40% of visible characters under 12px: warn."""

    rule_id = "font_legibility"
    rule_name = "Font Legibility"
    severity = "warning"

    def evaluate(self, data: CollectedData) -> Any:
        if not data.rendered.evaluated:
            return self._not_evaluated("rendered page unavailable", source="rendered")

        source = "rendered"
        min_px = FONT_LEGIBILITY_MIN_PX
        bad_ratio = FONT_LEGIBILITY_BAD_RATIO
        text_nodes = data.rendered.text_nodes or []
        details = {
            "source": source,
            "ruleset_version": RULESET_VERSION,
            "font_legibility_min_px": min_px,
            "font_legibility_bad_ratio": bad_ratio,
            "fix": "Increase body text to at least 12px so it is legible on small screens.",
        }

        total_chars = sum(int(t.get("char_count", 0)) for t in text_nodes)
        if total_chars == 0:
            return self._passed("No visible text to evaluate", details=details)

        bad_chars = sum(
            int(t.get("char_count", 0))
            for t in text_nodes
            if float(t.get("font_size_px", 0) or 0) < min_px
        )
        ratio = round(bad_chars / total_chars, 4)

        details.update(
            {
                "total_chars": total_chars,
                "bad_chars": bad_chars,
                "bad_ratio": ratio,
            }
        )

        if ratio > bad_ratio:
            return self._warned(
                f"{ratio:.0%} of visible characters are under {min_px}px (threshold {bad_ratio:.0%})",
                details=details,
            )

        return self._passed(
            f"{ratio:.0%} of visible characters are under {min_px}px (acceptable)",
            details=details,
        )


class InputFontSizeRule(MobileBaseRule):
    """input_font_size — fields under 16px can trigger iOS focus zoom: warn."""

    rule_id = "input_font_size"
    rule_name = "Input Font Size"
    severity = "warning"

    def evaluate(self, data: CollectedData) -> Any:
        if not data.rendered.evaluated:
            return self._not_evaluated("rendered page unavailable", source="rendered")

        source = "rendered"
        min_px = INPUT_FONT_SIZE_MIN_PX
        sizes = data.rendered.form_fields or []
        details = {
            "source": source,
            "ruleset_version": RULESET_VERSION,
            "input_font_size_min_px": min_px,
            "fix": "Set form field font size to at least 16px to prevent iOS focus zoom.",
        }

        small = [s for s in sizes if float(s or 0) < min_px]
        details["small_fields"] = small
        details["small_field_count"] = len(small)
        details["total_fields"] = len(sizes)

        if small:
            return self._warned(
                f"{len(small)} field(s) under {min_px}px may trigger iOS focus zoom",
                details=details,
            )

        return self._passed(
            f"All form fields are at least {min_px}px",
            details=details,
        )


# ── Overlays ───────────────────────────────────────────────────────────


class IntrusiveOverlayRule(MobileBaseRule):
    """intrusive_overlay — overlay covering >50% of viewport on load: warn.

    Heuristic only. Does not click anything.
    """

    rule_id = "intrusive_overlay"
    rule_name = "Intrusive Overlay"
    severity = "warning"

    def evaluate(self, data: CollectedData) -> Any:
        if not data.rendered.evaluated:
            return self._not_evaluated("rendered page unavailable", source="rendered")

        source = "rendered"
        limit = OVERLAY_VIEWPORT_SHARE_LIMIT
        overlays = data.rendered.overlays or []
        details = {
            "source": source,
            "ruleset_version": RULESET_VERSION,
            "overlay_viewport_share_limit": limit,
            "heuristic": True,
            "fix": "Avoid full-viewport overlays on load; use dismissible banners that cover a small share of the screen.",
        }

        intrusive = [o for o in overlays if float(o.get("viewport_share", 0)) > limit]
        details["intrusive_overlays"] = intrusive[:_MAX_OFFENDERS]
        details["intrusive_count"] = len(intrusive)

        if intrusive:
            return self._warned(
                f"{len(intrusive)} overlay(s) cover more than {limit:.0%} of the viewport (heuristic)",
                details=details,
            )

        return self._passed(
            "No intrusive full-viewport overlays detected",
            details=details,
        )


# ── CSS ────────────────────────────────────────────────────────────────

class ResponsiveCssRule(MobileBaseRule):
    """responsive_css — stylesheet width-based media queries.

    No width queries: warn, informational only if horizontal_overflow
    passed (fluid layouts are valid). Never penalise one stylesheet.
    """

    rule_id = "responsive_css"
    rule_name = "Responsive CSS"
    severity = "info"

    def evaluate(self, data: CollectedData) -> Any:
        source = "css"
        sheets = data.css_sheets or []
        details = {
            "source": source,
            "ruleset_version": RULESET_VERSION,
            "fix": "Add width-based media queries (min-width/max-width) so layouts adapt to small screens, or confirm a deliberately fluid design.",
        }

        total_width_queries = 0
        sheet_details: list[dict[str, Any]] = []
        for sheet in sheets:
            if not sheet.evaluated:
                continue
            analysis = analyse_width_queries(sheet.content or "")
            total_width_queries += analysis["count"]
            sheet_details.append(
                {
                    "url": sheet.url,
                    "content_hash": sheet.content_hash,
                    "width_query_count": analysis["count"],
                    "features": analysis["features"],
                }
            )
        details["sheets"] = sheet_details
        details["total_width_queries"] = total_width_queries

        if total_width_queries == 0:
            return self._warned(
                "No width-based media queries found in any stylesheet",
                details={**details, "informational": True},
            )

        return self._passed(
            f"{total_width_queries} width-based media query condition(s) across stylesheets",
            details=details,
        )


# ── Redirects ──────────────────────────────────────────────────────────


class MobileRedirectRule(MobileBaseRule):
    """mobile_redirect — same URL: pass; separate mobile URL: info; deep→home or status differs: fail."""

    rule_id = "mobile_redirect"
    rule_name = "Mobile Redirect"
    severity = "warning"

    def evaluate(self, data: CollectedData) -> Any:
        source = "raw"
        desktop = data.desktop
        mobile = data.mobile
        details = {
            "source": source,
            "ruleset_version": RULESET_VERSION,
            "fix": "Serve the same URL to desktop and mobile (responsive design), or use a consistent m-dot canonical.",
        }

        if not desktop.evaluated or not mobile.evaluated:
            return self._not_evaluated(
                "desktop or mobile fetch failed", source=source
            )

        d_final = desktop.final_url or desktop.url
        m_final = mobile.final_url or mobile.url
        d_status = desktop.status_code
        m_status = mobile.status_code

        details.update(
            {
                "desktop_url": d_final,
                "desktop_status": d_status,
                "mobile_url": m_final,
                "mobile_status": m_status,
            }
        )

        if d_final == m_final:
            return self._passed(
                "Desktop and mobile serve the same URL",
                details=details,
            )

        # Separate mobile URL (e.g. m-dot subdomain) → info.
        if self._is_separate_mobile_site(d_final, m_final):
            return self._result(
                STATUS_WARN,
                "Separate mobile URL detected (m-dot)",
                details={**details, "separate_mobile_url": True, "informational": True},
            )

        # Deep page redirected to mobile homepage, or status differs → fail.
        if self._is_homepage_redirect(d_final, m_final) or d_status != m_status:
            return self._failed(
                "Mobile deep page redirected to homepage or status differs from desktop",
                details={**details, "homepage_redirect": True},
            )

        return self._result(
            STATUS_WARN,
            "Desktop and mobile URLs differ",
            details={**details, "urls_differ": True},
        )

    @staticmethod
    def _is_separate_mobile_site(d_url: str, m_url: str) -> bool:
        from urllib.parse import urlsplit

        try:
            d_host = urlsplit(d_url).hostname or ""
            m_host = urlsplit(m_url).hostname or ""
        except ValueError:
            return False
        if not d_host or not m_host:
            return False
        # m-dot subdomain of the desktop host (or vice versa).
        return d_host in m_host or m_host in d_host

    @staticmethod
    def _is_homepage_redirect(d_url: str, m_url: str) -> bool:
        from urllib.parse import urlsplit

        try:
            d_path = urlsplit(d_url).path or "/"
            m_path = urlsplit(m_url).path or "/"
        except ValueError:
            return False
        # Mobile deep page (non-root desktop path) redirected to mobile root.
        return d_path not in ("", "/") and m_path in ("", "/")


# ── Content parity ─────────────────────────────────────────────────────


class ContentParityRule(MobileBaseRule):
    """content_parity — desktop vs mobile content equivalence."""

    rule_id = "content_parity"
    rule_name = "Content Parity"
    severity = "warning"

    def evaluate(self, data: CollectedData) -> Any:
        source = "raw"
        desktop = data.desktop
        mobile = data.mobile
        details = {
            "source": source,
            "ruleset_version": RULESET_VERSION,
            "fix": "Serve equivalent content (title, description, H1, canonical, robots) to desktop and mobile.",
        }

        if not desktop.evaluated or not mobile.evaluated:
            return self._not_evaluated(
                "desktop or mobile fetch failed", source=source
            )

        d_html = desktop.html or ""
        m_html = mobile.html or ""
        d_url = desktop.final_url or desktop.url
        m_url = mobile.final_url or mobile.url

        # Empty JS shell → not evaluated.
        if self._is_js_shell(d_html) or self._is_js_shell(m_html):
            return self._not_evaluated(
                "raw HTML is an empty JavaScript shell; content fields not evaluated",
                source=source,
                details={"js_shell": True},
            )

        d_signals = extract_signals(d_html, d_url)
        m_signals = extract_signals(m_html, m_url)

        details.update(
            {
                "desktop_title": d_signals["title"],
                "mobile_title": m_signals["title"],
                "desktop_description": d_signals["description"],
                "mobile_description": m_signals["description"],
                "desktop_h1": d_signals["h1"],
                "mobile_h1": m_signals["h1"],
                "desktop_canonical": d_signals["canonical"],
                "mobile_canonical": m_signals["canonical"],
                "desktop_word_count": d_signals["word_count"],
                "mobile_word_count": m_signals["word_count"],
                "desktop_internal_links": d_signals["internal_links_count"],
                "mobile_internal_links": m_signals["internal_links_count"],
                "desktop_robots": d_signals["robots_meta"],
                "mobile_robots": m_signals["robots_meta"],
                "desktop_jsonld_types": d_signals["jsonld_types"],
                "mobile_jsonld_types": m_signals["jsonld_types"],
            }
        )

        # Robots noindex/nofollow only on mobile → fail.
        if robots_blocks_indexing(m_signals["robots_meta"]) and not robots_blocks_indexing(
            d_signals["robots_meta"]
        ):
            return self._failed(
                "Mobile page blocks indexing (noindex/nofollow) while desktop does not",
                details={**details, "robots_mismatch": True},
            )

        failures: list[str] = []
        warns: list[str] = []

        # Title / description / H1 / canonical compared after whitespace normalisation.
        if not values_match(d_signals["title"], m_signals["title"]):
            failures.append("title mismatch")
        if not values_match(d_signals["description"], m_signals["description"]):
            failures.append("description mismatch")
        if not values_match(d_signals["h1"], m_signals["h1"]):
            failures.append("H1 mismatch")

        # A separate m-dot canonical pointing to desktop is correct, not a mismatch.
        d_canon = d_signals["canonical"]
        m_canon = m_signals["canonical"]
        if not values_match(d_canon, m_canon) and not self._m_dot_canonical_to_desktop(
            m_canon, d_url
        ):
            failures.append("canonical mismatch")

        # Word count / internal links lower on mobile by >10% → warn.
        wc_delta = parity_delta(d_signals["word_count"], m_signals["word_count"])
        il_delta = parity_delta(
            d_signals["internal_links_count"], m_signals["internal_links_count"]
        )
        if wc_delta > PARITY_WORD_LINK_DELTA:
            warns.append("word count lower on mobile")
        if il_delta > PARITY_WORD_LINK_DELTA:
            warns.append("internal links lower on mobile")

        # Missing JSON-LD type on mobile → warn.
        d_types = set(d_signals["jsonld_types"])
        m_types = set(m_signals["jsonld_types"])
        missing = d_types - m_types
        if missing:
            warns.append(f"missing JSON-LD type(s) on mobile: {', '.join(sorted(missing))}")

        details["failures"] = failures
        details["warns"] = warns

        if failures:
            return self._failed(
                f"Content parity issues: {', '.join(failures)}",
                details=details,
            )

        if warns:
            return self._warned(
                f"Content parity advisory: {', '.join(warns)}",
                details=details,
            )

        return self._passed(
            "Desktop and mobile content are equivalent",
            details=details,
        )

    @staticmethod
    def _is_js_shell(html: str) -> bool:
        import re

        if not html or len(html.strip()) < 50:
            return True
        visible = re.sub(r"<script[^>]*>.*?</script>", "", html or "", flags=re.DOTALL | re.IGNORECASE)
        visible = re.sub(r"<style[^>]*>.*?</style>", "", visible, flags=re.DOTALL | re.IGNORECASE)
        visible = re.sub(r"<[^>]+>", " ", visible)
        visible = re.sub(r"\s+", " ", visible).strip()
        return len(visible) < 10

    @staticmethod
    def _m_dot_canonical_to_desktop(m_canon: str, desktop_url: str) -> bool:
        """True when an m-dot canonical points back to the desktop page (correct)."""
        from urllib.parse import urlsplit

        if not m_canon or not desktop_url:
            return False
        try:
            m_host = urlsplit(m_canon).hostname or ""
            d_host = urlsplit(desktop_url).hostname or ""
            m_path = urlsplit(m_canon).path or "/"
            d_path = urlsplit(desktop_url).path or "/"
        except ValueError:
            return False
        # m-dot canonical whose path matches the desktop path (same page, different host).
        return bool(m_host and d_host and m_host != d_host and m_path == d_path)


__all__ = [
    "ContentParityRule",
    "FontLegibilityRule",
    "HorizontalOverflowRule",
    "InputFontSizeRule",
    "IntrusiveOverlayRule",
    "MobileRedirectRule",
    "ResponsiveCssRule",
    "TapTargetsRule",
    "ViewportPresentRule",
    "ViewportWidthRule",
    "ViewportZoomRule",
]
