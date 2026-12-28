"""
Viewport meta tag analyser — pure functions for parsing viewport
``content`` attributes from both raw HTML and the rendered DOM.
"""
from __future__ import annotations

import re
from typing import Any

_VIEWPORT_PROP_RE = re.compile(r"([a-z\-]+)\s*=\s*([^,]*)", re.IGNORECASE)


def parse_viewport(content: str | None) -> dict[str, Any]:
    """Parse a viewport meta ``content`` attribute into a dict of props.

    Returns a dict with lowercase keys (width, height, initial-scale,
    minimum-scale, maximum-scale, user-scalable, viewport-fit, ...) and the
    raw string. Missing/None content yields an empty dict.
    """
    props: dict[str, Any] = {"raw": content or ""}
    if not content:
        return props
    for match in _VIEWPORT_PROP_RE.finditer(content):
        key = match.group(1).strip().lower()
        value = match.group(2).strip()
        props[key] = value
    return props


def has_width_device_width(props: dict[str, Any]) -> bool:
    """True when width=device-width is present."""
    width = str(props.get("width", "")).strip()
    return width == "device-width"


def has_fixed_pixel_width(props: dict[str, Any]) -> bool:
    """True when width is a fixed pixel value (e.g. width=320)."""
    width = str(props.get("width", "")).strip()
    if not width or width == "device-width":
        return False
    return bool(re.fullmatch(r"\d+(\.\d+)?(px)?", width))


def zoom_disallowed(props: dict[str, Any]) -> bool:
    """True when user-scalable=no or maximum-scale < 5."""
    user_scalable = str(props.get("user-scalable", "")).strip().lower()
    if user_scalable in ("no", "0", "false"):
        return True
    maximum_scale = props.get("maximum-scale")
    if maximum_scale is not None:
        try:
            if float(maximum_scale) < 5.0:
                return True
        except (ValueError, TypeError):
            pass
    return False


def initial_scale_only(props: dict[str, Any]) -> bool:
    """True when only initial-scale is set (no width=device-width)."""
    return (
        not has_width_device_width(props)
        and not has_fixed_pixel_width(props)
        and "initial-scale" in props
    )


def count_viewport_tags(html: str) -> int:
    """Count viewport meta tags in raw HTML (best-effort, no parser dep)."""
    return len(re.compile(
        r"<meta[^>]+name\s*=\s*[\"']?viewport[\"']?",
        re.IGNORECASE,
    ).findall(html or ""))


__all__ = [
    "count_viewport_tags",
    "has_fixed_pixel_width",
    "has_width_device_width",
    "initial_scale_only",
    "parse_viewport",
    "zoom_disallowed",
]
