"""
MobileRuleRegistry — collects and runs all mobile BaseRule subclasses.

Mirrors core_seo.rules.registry.RuleRegistry but loads mobile checks
only. Fault-tolerant per rule: a rule that raises produces an error
RuleResult rather than aborting the whole page.
"""
from __future__ import annotations

import inspect
from typing import Any

from app.modules.category_check.core_seo.models import RuleResult, Severity

from .base import MobileBaseRule, STATUS_NOT_EVALUATED
from .checks import (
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

ALL_MOBILE_RULES: list[type[MobileBaseRule]] = [
    ViewportPresentRule,
    ViewportWidthRule,
    ViewportZoomRule,
    HorizontalOverflowRule,
    TapTargetsRule,
    FontLegibilityRule,
    InputFontSizeRule,
    IntrusiveOverlayRule,
    ResponsiveCssRule,
    MobileRedirectRule,
    ContentParityRule,
]

MOBILE_RULE_COUNT = len(ALL_MOBILE_RULES)


class MobileRuleRegistry:
    """Registry that collects mobile rule classes and instantiates/runs them."""

    def __init__(self) -> None:
        self._rules: list[MobileBaseRule] = []
        self._rule_classes: dict[str, type[MobileBaseRule]] = {}

    def register(self, rule_class: type[MobileBaseRule]) -> None:
        if not inspect.isclass(rule_class) or not issubclass(rule_class, MobileBaseRule):
            raise TypeError(f"{rule_class} is not a MobileBaseRule subclass")
        if rule_class.rule_id in self._rule_classes:
            return
        instance = rule_class()
        self._rules.append(instance)
        self._rule_classes[rule_class.rule_id] = rule_class

    def register_instance(self, instance: MobileBaseRule) -> None:
        if instance.rule_id in self._rule_classes:
            return
        self._rules.append(instance)
        self._rule_classes[instance.rule_id] = instance.__class__

    def get_rules(self) -> list[MobileBaseRule]:
        return list(self._rules)

    def run_all(self, data: Any) -> list[Any]:
        results: list[Any] = []
        for rule in self._rules:
            try:
                rule_results = rule.evaluate(data)
                if rule_results is None:
                    continue
                results.append(rule_results if isinstance(rule_results, list) else [rule_results])
            except Exception:
                results.append(_fallback_result(rule))
        # Flatten.
        flat: list[Any] = []
        for r in results:
            flat.extend(r if isinstance(r, list) else [r])
        return flat

    @property
    def rule_count(self) -> int:
        return len(self._rules)

    def __len__(self) -> int:
        return len(self._rules)

    def __iter__(self):
        return iter(self._rules)


def _fallback_result(rule: MobileBaseRule) -> Any:
    from ..models import MobileRuleResult

    return MobileRuleResult(
        rule_id=rule.rule_id,
        rule_name=rule.rule_name,
        status=STATUS_NOT_EVALUATED,
        message=f"Rule evaluation failed: {rule.rule_name}",
        score=None,
        recommendation="Check rule implementation for data mismatch",
        details={"error": True, "source": "rule"},
    )


def default_mobile_registry() -> MobileRuleRegistry:
    """Build a MobileRuleRegistry pre-loaded with all mobile checks."""
    registry = MobileRuleRegistry()
    for rule_class in ALL_MOBILE_RULES:
        registry.register(rule_class)
    return registry


__all__ = [
    "ALL_MOBILE_RULES",
    "MOBILE_RULE_COUNT",
    "MobileRuleRegistry",
    "default_mobile_registry",
]
