"""
Typed data models for the mobile-friendly audit pipeline.

These dataclasses sit between collectors (I/O), analysers (pure functions),
rules, the aggregator, and persistence. Rules never touch I/O; they receive
a :class:`CollectedData` and return :class:`MobileRuleResult` objects.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class RawFetch:
    """Result of a single HTTP fetch for one user-agent.

    Collected by the httpx collector after SSRF validation and manual
    redirect following. Every redirect hop is validated, including hops
    for stylesheets and @import rules.
    """

    url: str
    ua: str  # user-agent used for this fetch
    status_code: int = 0
    final_url: str = ""
    redirect_hops: list[dict[str, Any]] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    vary: str = ""
    x_robots_tag: str = ""
    html: str = ""
    html_size: int = 0
    error: str | None = None
    evaluated: bool = True  # False when fetch/render/parse failed


@dataclass(slots=True)
class CssSheet:
    """A single stylesheet, analysed once and keyed by content hash."""

    url: str
    content_hash: str
    media: str = ""  # link media attribute, "" when absent / "all"
    content: str = ""
    imported: bool = False  # True when reached via @import
    width_query_count: int = 0  # width-based media conditions found
    error: str | None = None
    evaluated: bool = True


@dataclass(slots=True)
class Rect:
    """Bounding box of a rendered element in CSS pixels."""

    x: float = 0.0
    y: float = 0.0
    width: float = 0.0
    height: float = 0.0

    @property
    def right(self) -> float:
        return self.x + self.width

    @property
    def bottom(self) -> float:
        return self.y + self.height


@dataclass(slots=True)
class TapTarget:
    """A visible tap target detected in the rendered page."""

    selector: str
    rect: Rect
    width: float = 0.0
    height: float = 0.0
    inline_in_sentence: bool = False
    undersized: bool = False  # under tap_target_min_px in either dimension


@dataclass(slots=True)
class TextNode:
    """A visible text node with computed font size and char count."""

    font_size_px: float
    char_count: int


@dataclass(slots=True)
class Overlay:
    """A fixed/sticky overlay and its share of the viewport."""

    selector: str
    viewport_share: float  # 0.0 - 1.0


@dataclass(slots=True)
class RenderedPage:
    """Result of rendering a page in an emulated smartphone browser."""

    viewport_meta_raw: str = ""  # raw content attribute from rendered DOM
    viewport_meta_present_raw_html: bool = False  # viewport tag in raw HTML
    scroll_width: float = 0.0
    device_width: float = 0.0
    dom_nodes_inspected: int = 0
    overflowing: list[dict[str, Any]] = field(default_factory=list)
    tap_targets: list[TapTarget] = field(default_factory=list)
    text_nodes: list[TextNode] = field(default_factory=list)
    form_fields: list[float] = field(default_factory=list)  # computed font sizes
    overlays: list[Overlay] = field(default_factory=list)
    is_js_shell: bool = False  # empty HTML shell populated only by JS
    error: str | None = None
    evaluated: bool = True


@dataclass(slots=True)
class CollectedData:
    """All data collected for one page, consumed by the rule engine.

    Combines raw HTML (desktop + smartphone UA), stylesheets, and the
    rendered smartphone view. Rules are pure functions over this object.
    """

    url: str
    page_id: str  # (audit_id, page_id) identity used for idempotent upsert
    audit_id: str

    desktop: RawFetch = field(default_factory=RawFetch)
    mobile: RawFetch = field(default_factory=RawFetch)
    css_sheets: list[CssSheet] = field(default_factory=list)
    rendered: RenderedPage = field(default_factory=RenderedPage)

    @property
    def primary_url(self) -> str:
        """The final URL to compare parity against (mobile fetch preferred)."""
        return self.mobile.final_url or self.desktop.final_url or self.url


@dataclass(slots=True)
class MobileRuleResult:
    """Output of a single mobile rule evaluation.

    Matches the spec's rule output shape: ruleId, ruleName, status,
    message, details.
    """

    rule_id: str
    rule_name: str
    status: str  # "pass" | "warn" | "fail" | "not_evaluated"
    message: str
    recommendation: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "rule_name": self.rule_name,
            "status": self.status,
            "message": self.message,
            "recommendation": self.recommendation,
            "details": self.details or {},
        }


@dataclass(slots=True)
class PageMobileResult:
    """Per-page mobile audit result, stored idempotently on (audit_id, page_id, rule_id)."""

    url: str
    page_id: str
    audit_id: str
    rule_results: list[MobileRuleResult] = field(default_factory=list)
    evaluated_count: int = 0
    total_count: int = 0
    status: str = "completed"  # completed | failed | not_evaluated

    @property
    def passed(self) -> int:
        return sum(1 for r in self.rule_results if r.status == "pass")

    @property
    def failed(self) -> int:
        return sum(1 for r in self.rule_results if r.status == "fail")

    @property
    def warned(self) -> int:
        return sum(1 for r in self.rule_results if r.status == "warn")

    @property
    def not_evaluated(self) -> int:
        return sum(1 for r in self.rule_results if r.status == "not_evaluated")


@dataclass(slots=True)
class RuleGroup:
    """A group of identical issues (same rule + selector signature or stylesheet hash)."""

    rule_id: str
    rule_name: str
    signature: str  # selector signature or stylesheet hash
    issue_type: str  # "selector" | "stylesheet" | "page-level"
    pages: list[str] = field(default_factory=list)
    page_count: int = 0
    sample_url: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class TopFix:
    """A top fix ordered by severity x pages affected."""

    rule_id: str
    rule_name: str
    severity: str  # "critical" | "warning" | "info"
    pages_affected: int
    total_pages: int
    suggestion: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class SiteMobileSummary:
    """Site-wide mobile analysis after all pages are final."""

    audit_id: str
    start_url: str
    total_pages: int = 0
    evaluated_pages: int = 0
    coverage: float = 0.0  # evaluated / total
    coverage_label: str = "complete"  # "complete" | "partial"

    # Per-rule aggregates: rule_id -> {pass, warn, fail, not_evaluated, percent_pass, affected_urls}
    rule_aggregates: dict[str, dict[str, Any]] = field(default_factory=dict)

    # Grouped identical issues
    issue_groups: list[RuleGroup] = field(default_factory=list)

    # Viewport values that differ across pages
    viewport_variants: list[dict[str, Any]] = field(default_factory=list)

    # Site-level findings
    separate_mobile_site: bool = False
    dynamic_serving: bool = False
    site_level_findings: list[dict[str, Any]] = field(default_factory=list)

    # Top fixes ordered by severity x pages affected
    top_fixes: list[TopFix] = field(default_factory=list)

    status: str = "completed"


__all__ = [
    "CollectedData",
    "CssSheet",
    "MobileRuleResult",
    "Overlay",
    "PageMobileResult",
    "RawFetch",
    "Rect",
    "RenderedPage",
    "RuleGroup",
    "SiteMobileSummary",
    "TapTarget",
    "TextNode",
    "TopFix",
]
