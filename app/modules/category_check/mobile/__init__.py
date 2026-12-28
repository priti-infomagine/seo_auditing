"""
Mobile-friendly audit module.

Public API:
    MobileAuditService   — main orchestrator for mobile audits
    MobileAuditConfig    — pydantic request schema
    router               — FastAPI router with /crawl, /status, /report, /ws
    crawl_page_task      — Celery task for single-page static checks
    render_page_task     — Celery task for rendered checks (browser queue)
    run_audit            — Celery task for full mobile audit
    finalize_audit_task  — Celery task for site finalisation (exactly once)
"""
from __future__ import annotations

from .aggregator import aggregate_site
from .config import MobileConfig
from .events import MobileEventBus
from .models import CollectedData
from .pipeline import MobileAuditService
from .router import router as mobile_router
from .rules.base import MobileBaseRule
from .rules.checks import (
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
from .rules.registry import (
    ALL_MOBILE_RULES,
    MOBILE_RULE_COUNT,
    MobileRuleRegistry,
    default_mobile_registry,
)
from .schema import (
    MobileAuditConfig,
    MobileAuditReportResponse,
    MobileAuditStartedResponse,
    MobileAuditStatusResponse,
    MobilePageResultSchema,
    MobileRuleResultSchema,
)
from .storage import WriteBehindStore
from .tasks import (
    CELERY_AVAILABLE,
    run_audit,
)

__all__ = [
    "MobileAuditService",
    "MobileAuditConfig",
    "MobileEventBus",
    "MobileBaseRule",
    "CollectedData",
    "MobileRuleRegistry",
    "default_mobile_registry",
    "ALL_MOBILE_RULES",
    "MOBILE_RULE_COUNT",
    "aggregate_site",
    "WriteBehindStore",
    "mobile_router",
    # Rules
    "ViewportPresentRule",
    "ViewportWidthRule",
    "ViewportZoomRule",
    "HorizontalOverflowRule",
    "TapTargetsRule",
    "FontLegibilityRule",
    "InputFontSizeRule",
    "IntrusiveOverlayRule",
    "ResponsiveCssRule",
    "MobileRedirectRule",
    "ContentParityRule",
    # Schema
    "MobileAuditStartedResponse",
    "MobileAuditStatusResponse",
    "MobileAuditReportResponse",
    "MobilePageResultSchema",
    "MobileRuleResultSchema",
    # Tasks
    "run_audit",
    "CELERY_AVAILABLE",
]


def register_with_app(app: Any) -> None:
    """Register all mobile routes on a FastAPI app."""
    from fastapi import FastAPI

    if isinstance(app, FastAPI):
        app.include_router(mobile_router)
