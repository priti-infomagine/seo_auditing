"""
CSS media-query analyser for the mobile-friendly check module.

Parses stylesheets with tinycss2 (a real CSS parser, not regex) and counts
width-based media conditions only:

* ``min-width``, ``max-width``, ``width`` (``(min-width: 768px)``)
* range syntax ``(width >= 768px)``
* conditions nested inside ``@supports`` or ``@layer``

``print`` queries do not count. Each unique stylesheet is analysed once
(keyed by content hash) elsewhere; this module is pure: it takes CSS text
and returns a count + descriptions.
"""
from __future__ import annotations

from typing import Any

import tinycss2

_WIDTH_FEATURES = ("width", "min-width", "max-width")
_LOGIC_OPERATORS = ("and", "or", "not")


def _is_at_rule(node: Any) -> bool:
    return hasattr(node, "lower_at_keyword") and hasattr(node, "prelude")


def _iter_prelude_tokens(prelude: list[Any]):
    """Yield every component-value token in a media query prelude,
    descending into parentheses blocks (range syntax)."""
    for token in prelude:
        yield token
        content = getattr(token, "content", None)
        if content is not None:
            yield from _iter_prelude_tokens(content)


def _top_level_idents(prelude: list[Any]) -> list[str]:
    """Ident tokens that are direct children of the prelude (media type /
    logical operators), not nested inside parentheses."""
    return [
        str(token.value).lower()
        for token in prelude
        if getattr(token, "type", "") == "ident"
    ]


def _width_features_in(prelude: list[Any]) -> list[str]:
    """Width feature names found anywhere in the prelude (incl. parens)."""
    found: list[str] = []
    for token in _iter_prelude_tokens(prelude):
        if getattr(token, "type", "") == "ident":
            name = str(token.value).lower()
            if name in _WIDTH_FEATURES and name not in found:
                found.append(name)
    return found


def analyse_width_queries(css_text: str) -> dict[str, Any]:
    """Analyse CSS text for width-based media conditions.

    Args:
        css_text: Raw stylesheet text.

    Returns:
        Dict with ``count`` (number of distinct width conditions),
        ``features`` (list of feature names found), and ``has_width_query``
        (bool). ``print`` queries are excluded.
    """
    result: dict[str, Any] = {
        "count": 0,
        "features": [],
        "has_width_query": False,
    }
    if not css_text:
        return result

    try:
        nodes = tinycss2.parse_stylesheet(css_text, skip_comments=True, skip_whitespace=True)
    except Exception:
        return result

    seen_features: set[str] = set()

    def walk(node: Any) -> None:
        if not _is_at_rule(node):
            return
        keyword = str(getattr(node, "lower_at_keyword", "")).lower()
        if keyword == "media":
            prelude = getattr(node, "prelude", []) or []
            top_idents = _top_level_idents(prelude)
            # ``print`` queries do not count toward responsive CSS.
            if "print" in top_idents:
                return
            for feature in _width_features_in(prelude):
                if feature not in seen_features:
                    seen_features.add(feature)
        # Recurse into @supports / @layer / nested at-rule content so width
        # queries nested there are counted too.
        content = getattr(node, "content", None)
        if content:
            for child in content:
                walk(child)

    for node in nodes:
        walk(node)

    result["count"] = len(seen_features)
    result["features"] = sorted(seen_features)
    result["has_width_query"] = len(seen_features) > 0
    return result


__all__ = ["analyse_width_queries"]
