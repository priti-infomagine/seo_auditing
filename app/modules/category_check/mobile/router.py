"""
FastAPI router for the mobile-friendly audit category.

Endpoints:
    POST /crawl          — start a mobile audit
    GET  /status/{id}    — poll audit status
    GET  /report/{id}    — retrieve full mobile audit report
    WS  /ws/{id}         — real-time mobile audit progress
"""
from __future__ import annotations

import asyncio
import uuid

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect

from app.core.logger import logger

from .events import MobileEventBus
from .pipeline import MobileAuditService
from .schema import (
    MobileAuditConfig,
    MobileAuditReportResponse,
    MobileAuditStartedResponse,
    MobileAuditStatusResponse,
)
from .tasks import CELERY_AVAILABLE, run_audit

router = APIRouter()

_service: MobileAuditService | None = None


def get_service() -> MobileAuditService:
    global _service
    if _service is None:
        _service = MobileAuditService()
    return _service


@router.post("/crawl", response_model=MobileAuditStartedResponse, status_code=202)
async def start_mobile_audit(config: MobileAuditConfig) -> MobileAuditStartedResponse:
    """Start a mobile-friendly audit."""
    audit_id = str(uuid.uuid4())
    MobileEventBus.reset_counters(audit_id)
    MobileEventBus.set_audit_state(
        audit_id,
        status="started",
        start_url=str(config.url),
        # total_pages=config.max_pages,
        started_at=__import__("datetime").datetime.utcnow().isoformat(),
    )

    page_urls = [str(config.url)]

    if not CELERY_AVAILABLE:
        logger.error("Mobile audit: Celery not available for audit_id=%s", audit_id)
        raise HTTPException(
            status_code=503,
            detail="Mobile audit cannot be queued: Celery worker is not available.",
        )

    try:
        await asyncio.to_thread(
            run_audit.delay,
            str(config.url),
            page_urls,
            max_pages=config.max_pages,
            audit_id=audit_id,
        )
        logger.info(
            "Mobile audit dispatched to Celery (queue=crawler): audit_id=%s url=%s max_pages=%s",
            audit_id,
            config.url,
            config.max_pages,
        )
    except Exception as exc:
        # Broker unavailable or task not registered: return 503 instead of
        # falling back to inline execution.
        logger.error(
            "Mobile audit Celery dispatch failed for %s: %s", audit_id, exc
        )
        raise HTTPException(
            status_code=503,
            detail=f"Mobile audit could not be queued: {exc}",
        ) from exc

    return MobileAuditStartedResponse(
        audit_id=audit_id,
        status="started",
        dispatched_to="celery:crawler",
    )


@router.get("/status/{audit_id}", response_model=MobileAuditStatusResponse)
async def get_mobile_audit_status(audit_id: str) -> MobileAuditStatusResponse:
    """Poll mobile audit progress."""
    service = get_service()
    status_data = service.get_audit_status(audit_id)
    if status_data.get("status") == "unknown":
        raise HTTPException(status_code=404, detail=f"Mobile audit {audit_id} not found")

    events = MobileEventBus.get_events_for_audit(audit_id)
    status_data["events"] = events[-50:]
    return MobileAuditStatusResponse(**status_data)


@router.get("/report/{audit_id}", response_model=MobileAuditReportResponse)
async def get_mobile_audit_report(audit_id: str) -> MobileAuditReportResponse:
    """Retrieve the full mobile audit report."""
    service = get_service()
    result = service.get_report(audit_id)
    if result is None:
        raise HTTPException(
            status_code=404,
            detail=f"Mobile audit {audit_id} not found or still running",
        )

    pages_raw = result.get("pages", []) or []
    pages = []
    for p in pages_raw:
        if isinstance(p, dict):
            pages.append(
                {
                    "url": p.get("url", ""),
                    "page_id": p.get("page_id", ""),
                    "status": p.get("status", "completed"),
                    "passed": p.get("passed", 0),
                    "failed": p.get("failed", 0),
                    "warned": p.get("warned", 0),
                    "not_evaluated": p.get("not_evaluated", 0),
                    "total_rules": p.get("total_rules", 0),
                    "evaluated_count": p.get("evaluated_count", 0),
                    "total_count": p.get("total_count", 0),
                    "results": p.get("rule_results", []),
                }
            )

    return MobileAuditReportResponse(
        audit_id=result.get("audit_id", audit_id),
        status=result.get("status", ""),
        start_url=result.get("start_url"),
        total_pages=result.get("total_pages", 0),
        pages_done=result.get("crawled_pages", 0),
        pages_failed=result.get("pages_failed", 0),
        rules_passed=result.get("rules_passed", 0),
        rules_failed=result.get("rules_failed", 0),
        pass_percentage=result.get("pass_percentage", 0.0),
        coverage=result.get("coverage", 0.0),
        coverage_label=result.get("coverage_label", "complete"),
        rule_aggregates=result.get("rule_aggregates", {}),
        issue_groups=result.get("issue_groups", []),
        viewport_variants=result.get("viewport_variants", []),
        separate_mobile_site=result.get("separate_mobile_site", False),
        dynamic_serving=result.get("dynamic_serving", False),
        site_level_findings=result.get("site_level_findings", []),
        top_fixes=result.get("top_fixes", []),
        pages=pages,
        errors=[],
    )


@router.websocket("/ws/{audit_id}")
async def mobile_audit_websocket(websocket: WebSocket, audit_id: str) -> None:
    """Stream mobile audit progress events and the final report."""
    await websocket.accept()
    state = await asyncio.to_thread(MobileEventBus.get_audit_state, audit_id)
    if not state:
        await websocket.close(code=4404, reason="Mobile audit not found")
        return

    try:
        after_seq = 0
        while True:
            events = await asyncio.to_thread(
                MobileEventBus.get_events_for_audit, audit_id
            )
            new_events = [e for e in events if int(e.get("seq", 0)) > after_seq]
            for event in new_events:
                await websocket.send_json({"type": "event", **event})
                after_seq = max(after_seq, int(event.get("seq", 0)))

            state = await asyncio.to_thread(MobileEventBus.get_audit_state, audit_id)
            if state.get("status") in {"completed", "failed"}:
                report = await asyncio.to_thread(MobileEventBus.get_audit_state, audit_id)
                await websocket.send_json(
                    {
                        "type": "final",
                        "audit_id": audit_id,
                        "status": state.get("status"),
                        "report": report.get("report") if isinstance(report, dict) else None,
                    }
                )
                return
            await asyncio.sleep(0.5)
    except WebSocketDisconnect:
        return


__all__ = ["router"]
