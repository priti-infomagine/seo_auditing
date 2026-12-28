"""
Pydantic schemas for the mobile-friendly audit API layer.
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class MobileAuditConfig(BaseModel):
    """Request body for starting a mobile audit."""

    model_config = ConfigDict(from_attributes=True)

    url: str = Field(..., description="The start URL to audit", min_length=1)
    max_pages: int = Field(default=10, ge=1, le=100, description="Maximum pages to audit")


class MobileAuditStartedResponse(BaseModel):
    """Response returned when a mobile audit is started."""

    model_config = ConfigDict(from_attributes=True)

    audit_id: str = Field(..., description="Unique audit identifier")
    status: str = Field(..., description="Initial status (always 'started')")
    message: str = Field(default="Mobile audit started successfully")
    dispatched_to: str = Field(
        default="celery:crawler",
        description="Where the audit task was dispatched (always 'celery:crawler')",
    )


class MobileAuditStatusResponse(BaseModel):
    """Response for polling mobile audit status."""

    model_config = ConfigDict(from_attributes=True)

    audit_id: str
    status: str
    start_url: str | None = None
    coverage: float | None = None
    total_pages: int = 0
    pages_done: int = 0
    pages_failed: int = 0
    rules_passed: int = 0
    rules_failed: int = 0
    pass_percentage: float = 0.0
    events: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Recent events emitted during the mobile audit pipeline",
    )


class MobileRuleResultSchema(BaseModel):
    """Schema for a single mobile rule result."""

    model_config = ConfigDict(from_attributes=True)

    rule_id: str
    rule_name: str
    status: str
    message: str
    recommendation: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class MobilePageResultSchema(BaseModel):
    """Schema for a single page mobile result."""

    model_config = ConfigDict(from_attributes=True)

    url: str
    page_id: str
    status: str = "completed"
    passed: int = 0
    failed: int = 0
    warned: int = 0
    not_evaluated: int = 0
    total_rules: int = 0
    evaluated_count: int = 0
    total_count: int = 0
    results: list[MobileRuleResultSchema] = Field(default_factory=list)


class MobileAuditReportResponse(BaseModel):
    """Full mobile audit report response."""

    model_config = ConfigDict(from_attributes=True)

    audit_id: str
    status: str
    start_url: str | None = None
    total_pages: int = 0
    pages_done: int = 0
    pages_failed: int = 0
    rules_passed: int = 0
    rules_failed: int = 0
    pass_percentage: float = 0.0
    coverage: float = 0.0
    coverage_label: str = "complete"
    rule_aggregates: dict[str, Any] = Field(default_factory=dict)
    issue_groups: list[dict[str, Any]] = Field(default_factory=list)
    viewport_variants: list[dict[str, Any]] = Field(default_factory=list)
    separate_mobile_site: bool = False
    dynamic_serving: bool = False
    site_level_findings: list[dict[str, Any]] = Field(default_factory=list)
    top_fixes: list[dict[str, Any]] = Field(default_factory=list)
    pages: list[MobilePageResultSchema] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


__all__ = [
    "MobileAuditConfig",
    "MobileAuditReportResponse",
    "MobileAuditStartedResponse",
    "MobileAuditStatusResponse",
    "MobilePageResultSchema",
    "MobileRuleResultSchema",
]
