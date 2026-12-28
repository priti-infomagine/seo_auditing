"""
Mobile-friendly check module constants.

Default limits, thresholds, and SSRF blocked networks for the mobile
audit category. All values are overridable via MobileConfig.from_dict()
and are stored with results under ``ruleset_version`` so audits remain
reproducible when defaults change.
"""
from __future__ import annotations

# ── Ruleset version ────────────────────────────────────────────────────
RULESET_VERSION = "mobile/v1"

# ── Device / viewport defaults (smartphone emulation) ──────────────────
DEFAULT_DEVICE_WIDTH = 360
DEFAULT_DEVICE_HEIGHT = 800
DEFAULT_DEVICE_SCALE_FACTOR = 3
DEFAULT_IS_MOBILE = True
DEFAULT_HAS_TOUCH = True

SMARTPHONE_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"
)
DESKTOP_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# ── Rule thresholds ────────────────────────────────────────────────────
FONT_LEGIBILITY_MIN_PX = 12.0
FONT_LEGIBILITY_BAD_RATIO = 0.40  # >40% of visible chars under 12px -> warn
INPUT_FONT_SIZE_MIN_PX = 16.0  # under 16px can trigger iOS focus zoom
TAP_TARGET_MIN_PX = 24  # WCAG 2.2 SC 2.5.8 minimum touch target
TAP_TARGET_ADVISORY_MAX_PX = 47  # 24-47px -> pass with advisory
OVERLAY_VIEWPORT_SHARE_LIMIT = 0.50  # overlay covering >50% -> warn
ZOOM_MAXIMUM_SCALE_MIN = 5.0  # maximum-scale < 5 -> fail
HORIZONTAL_OVERLAY_TOLERANCE_PX = 1  # scrollWidth > deviceWidth + 1px -> fail
PARITY_WORD_LINK_DELTA = 0.10  # >10% lower word count / internal links -> warn

# ── Network / SSRF limits ──────────────────────────────────────────────
ALLOWED_SCHEMES = ("http", "https")
ALLOWED_PORTS = (80, 443)
DEFAULT_MAX_REDIRECTS = 5
DEFAULT_MAX_REQUESTS_PER_PAGE = 50

# ── Size caps ──────────────────────────────────────────────────────────
DEFAULT_MAX_HTML_SIZE = 2 * 1024 * 1024  # 2 MB
DEFAULT_MAX_CSS_SIZE = 512 * 1024  # 512 KB per stylesheet
DEFAULT_MAX_CSS_COUNT = 20  # stylesheets per page
DEFAULT_MAX_CSS_TOTAL_BYTES = 2 * 1024 * 1024  # 2 MB total CSS per page
DEFAULT_MAX_DOM_NODES = 50000  # DOM nodes inspected per page

# ── Rendering limits ───────────────────────────────────────────────────
DEFAULT_PAGE_DEADLINE_SECONDS = 60
DEFAULT_SETTLE_SECONDS = 1.0
DEFAULT_SCROLL_STEPS = 8
DEFAULT_SCROLL_STEP_MS = 250

# ── Concurrency / browser lifecycle ────────────────────────────────────
DEFAULT_BROWSER_CONCURRENCY = 1  # one browser per worker process
DEFAULT_MAX_PAGES_PER_BROWSER = 50  # recycle browser after N pages
DEFAULT_PER_HOST_CONCURRENCY = 2
DEFAULT_PER_HOST_DELAY_MS = 500

# ── Site scoring ───────────────────────────────────────────────────────
SITE_SCORE_PARTIAL_COVERAGE = 0.80  # <80% coverage -> label partial

# ── SSRF blocked networks (mirrors core_seo, self-contained) ───────────
BLOCKED_IP_NETWORKS = [
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.0.2.0/24",
    "192.88.99.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "224.0.0.0/4",
    "240.0.0.0/4",
    "255.255.255.255/32",
    "::1/128",
    "fc00::/7",
    "fe80::/10",
    "ff00::/8",
]

BLOCKED_HOST_SUFFIXES = (
    ".local",
    ".localhost",
    ".internal",
    ".lan",
    ".corp",
    ".home",
)

BLOCKED_HOSTS = {
    "localhost",
}

__all__ = [
    "ALLOWED_PORTS",
    "ALLOWED_SCHEMES",
    "BLOCKED_HOSTS",
    "BLOCKED_HOST_SUFFIXES",
    "BLOCKED_IP_NETWORKS",
    "DEFAULT_DEVICE_HEIGHT",
    "DEFAULT_DEVICE_SCALE_FACTOR",
    "DEFAULT_DEVICE_WIDTH",
    "DEFAULT_HAS_TOUCH",
    "DEFAULT_IS_MOBILE",
    "DEFAULT_MAX_CSS_COUNT",
    "DEFAULT_MAX_CSS_SIZE",
    "DEFAULT_MAX_CSS_TOTAL_BYTES",
    "DEFAULT_MAX_DOM_NODES",
    "DEFAULT_MAX_HTML_SIZE",
    "DEFAULT_MAX_PAGES_PER_BROWSER",
    "DEFAULT_MAX_REQUESTS_PER_PAGE",
    "DEFAULT_MAX_REDIRECTS",
    "DEFAULT_PAGE_DEADLINE_SECONDS",
    "DEFAULT_PER_HOST_CONCURRENCY",
    "DEFAULT_PER_HOST_DELAY_MS",
    "DEFAULT_SCROLL_STEP_MS",
    "DEFAULT_SCROLL_STEPS",
    "DEFAULT_SETTLE_SECONDS",
    "FONT_LEGIBILITY_BAD_RATIO",
    "FONT_LEGIBILITY_MIN_PX",
    "HORIZONTAL_OVERLAY_TOLERANCE_PX",
    "INPUT_FONT_SIZE_MIN_PX",
    "OVERLAY_VIEWPORT_SHARE_LIMIT",
    "PARITY_WORD_LINK_DELTA",
    "RULESET_VERSION",
    "SITE_SCORE_PARTIAL_COVERAGE",
    "SMARTPHONE_USER_AGENT",
    "TAP_TARGET_ADVISORY_MAX_PX",
    "TAP_TARGET_MIN_PX",
    "ZOOM_MAXIMUM_SCALE_MIN",
    "DESKTOP_USER_AGENT",
]
