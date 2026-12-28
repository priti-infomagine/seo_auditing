"""
MobileBaseRule — abstract base class for mobile-friendly rules.

Each rule defines class-level metadata (rule_id, rule_name, severity) and
implements ``evaluate(data: CollectedData) -> MobileRuleResult``. Rules are
pure functions over collected data: they never perform I/O.

A fetch, render, or parse failure is reported as ``not_evaluated`` with a
reason, never as a pass or a fail, and is excluded from scoring.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from ..models import CollectedData, MobileRuleResult

# Allowed status values for mobile rule results.
STATUS_PASS = "pass"
STATUS_WARN = "warn"
STATUS_FAIL = "fail"
STATUS_NOT_EVALUATED = "not_evaluated"

ALLOWED_STATUSES = {STATUS_PASS, STATUS_WARN, STATUS_FAIL, STATUS_NOT_EVALUATED}

# Severity mapping used when persisting results to the DB / events.
STATUS_TO_SEVERITY = {
    STATUS_PASS: "passed",
    STATUS_WARN: "warning",
    STATUS_FAIL: "critical",
    STATUS_NOT_EVALUATED: "info",
}


class MobileBaseRule(ABC):
    """Abstract base class for mobile-friendly rules.

    Subclasses define class-level metadata and implement :meth:`evaluate`.
    """

    rule_id: str = ""
    rule_name: str = ""
    severity: str = "warning"

    def __init__(self) -> None:
        if not self.rule_id:
            raise ValueError(f"Rule {self.__class__.__name__} must define rule_id")
        if not self.rule_name:
            raise ValueError(f"Rule {self.__class__.__name__} must define rule_name")
        if self.severity not in ("critical", "warning", "info", "passed"):
            raise ValueError(
                f"Rule {self.__class__.__name__} has invalid severity {self.severity!r}"
            )

    @abstractmethod
    def evaluate(self, data: CollectedData) -> MobileRuleResult:
        """Evaluate the rule against collected page data.

        Args:
            data: CollectedData (raw fetches + stylesheets + rendered page).

        Returns:
            A single MobileRuleResult. Use :meth:`_not_evaluated` when the
            rule cannot be evaluated due to a fetch/render/parse failure.
        """
        ...

    def _result(
        self,
        status: str,
        message: str,
        recommendation: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> MobileRuleResult:
        """Helper to build a MobileRuleResult with this rule's metadata."""
        if status not in ALLOWED_STATUSES:
            raise ValueError(f"Invalid status {status!r}; must be one of {ALLOWED_STATUSES}")
        return MobileRuleResult(
            rule_id=self.rule_id,
            rule_name=self.rule_name,
            status=status,
            message=message,
            recommendation=recommendation,
            details=details or {},
        )

    def _passed(
        self,
        message: str,
        details: dict[str, Any] | None = None,
        recommendation: str | None = None,
    ) -> MobileRuleResult:
        return self._result(STATUS_PASS, message, details=details, recommendation=recommendation)

    def _warned(
        self,
        message: str,
        details: dict[str, Any] | None = None,
        recommendation: str | None = None,
    ) -> MobileRuleResult:
        return self._result(STATUS_WARN, message, details=details, recommendation=recommendation)

    def _failed(
        self,
        message: str,
        details: dict[str, Any] | None = None,
        recommendation: str | None = None,
    ) -> MobileRuleResult:
        return self._result(STATUS_FAIL, message, details=details, recommendation=recommendation)

    def _not_evaluated(
        self,
        reason: str,
        source: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> MobileRuleResult:
        """Report that the rule could not be evaluated (never a pass/fail)."""
        merged = {"evaluated": False, "reason": reason}
        if source:
            merged["source"] = source
        if details:
            merged.update(details)
        return self._result(
            STATUS_NOT_EVALUATED,
            f"Not evaluated: {reason}",
            details=merged,
            recommendation="Re-run the audit once the underlying fetch/render/parse issue is resolved.",
        )


__all__ = [
    "ALLOWED_STATUSES",
    "STATUS_FAIL",
    "STATUS_NOT_EVALUATED",
    "STATUS_PASS",
    "STATUS_TO_SEVERITY",
    "STATUS_WARN",
    "MobileBaseRule",
]
