"""FastAPI routes for queued GEO website audits."""
from __future__ import annotations

import asyncio
import uuid

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.modules.category_check.geo.db_models.audit_db import GeoAuditRecord
from app.modules.category_check.geo.events import GeoEventBus
from app.modules.category_check.geo.schema import (
    GeoAuditConfig,
    GeoAuditReportResponse,
    GeoAuditStartedResponse,
    GeoAuditStatusResponse,
)
from app.modules.category_check.geo.standalone_tasks import CELERY_AVAILABLE as STANDALONE_CELERY_AVAILABLE, run_audit as run_standalone_audit

router = APIRouter(prefix="/geo")


@router.post("/crawl", response_model=GeoAuditStartedResponse, status_code=202)
async def start_geo_audit(config: GeoAuditConfig) -> GeoAuditStartedResponse:
    audit_id = str(uuid.uuid4())
    start_url = str(config.url)
    GeoEventBus.initialize(audit_id, start_url)
    GeoEventBus.emit(audit_id, "audit_queued", {"start_url": start_url, "max_pages": config.max_pages, "sitemap_required": True})
    task_args = (audit_id, start_url, config.max_pages)

    if STANDALONE_CELERY_AVAILABLE:
        try:
            await asyncio.to_thread(run_standalone_audit.delay, *task_args)
        except Exception as exc:  # noqa: BLE001
            GeoEventBus.set_state(audit_id, status="failed", stage="dispatch_failed", error=f"{type(exc).__name__}: {exc}")
            raise HTTPException(status_code=503, detail="GEO audit could not be queued.") from exc
    else:
        await asyncio.to_thread(run_standalone_audit, *task_args)

    return GeoAuditStartedResponse(audit_id=audit_id, status="started", message="GEO audit started")


@router.get("/status/{audit_id}", response_model=GeoAuditStatusResponse)
async def get_geo_audit_status(
    audit_id: str,
    db: AsyncSession = Depends(get_db),
) -> GeoAuditStatusResponse:
    state = GeoEventBus.get_state(audit_id)
    if not state:
        record = await db.get(GeoAuditRecord, audit_id)
        if record is None:
            raise HTTPException(status_code=404, detail=f"GEO audit {audit_id} not found")
        state = record.to_dict()

    events = GeoEventBus.get_events(audit_id)
    return GeoAuditStatusResponse(
        audit_id=audit_id,
        status=str(state.get("status", "unknown")),
        start_url=state.get("start_url"),
        stage=state.get("stage"),
        total_pages=int(state.get("total_pages", 0) or 0),
        pages_done=int(state.get("pages_done", 0) or 0),
        pages_failed=int(state.get("pages_failed", 0) or 0),
        error=state.get("error"),
        events=events[-50:],
    )


@router.get("/report/{audit_id}", response_model=GeoAuditReportResponse)
async def get_geo_audit_report(
    audit_id: str,
    db: AsyncSession = Depends(get_db),
) -> GeoAuditReportResponse:
    report = GeoEventBus.get_report(audit_id)
    state = GeoEventBus.get_state(audit_id)
    if report is None:
        record = await db.get(GeoAuditRecord, audit_id)
        if record is None:
            raise HTTPException(status_code=404, detail=f"GEO audit {audit_id} not found")
        report = record.get_report()
        if report is None:
            raise HTTPException(
                status_code=409,
                detail=f"GEO audit {audit_id} is {record.status.value} and has no report yet",
            )
    if report.get("status") not in {"completed", "failed"} and state.get("status") in {
        "queued",
        "running",
    }:
        raise HTTPException(status_code=409, detail=f"GEO audit {audit_id} is still running")
    return GeoAuditReportResponse(
        audit_id=audit_id,
        status=str(report.get("status", state.get("status", "unknown"))),
        report=report,
    )


@router.websocket("/ws/{audit_id}")
async def geo_audit_websocket(websocket: WebSocket, audit_id: str) -> None:
    """Stream progress events and the final report for one GEO audit."""
    try:
        after_seq = int(websocket.query_params.get("after_seq", "0"))
        if after_seq < 0:
            raise ValueError("after_seq must be non-negative")
    except ValueError:
        await websocket.close(code=4400, reason="after_seq must be a non-negative integer")
        return

    await websocket.accept()
    state = await asyncio.to_thread(GeoEventBus.get_state, audit_id)
    if not state:
        await websocket.close(code=4404, reason="GEO audit not found")
        return

    try:
        while True:
            events = await asyncio.to_thread(GeoEventBus.get_events, audit_id, after_seq)
            for event in events:
                await websocket.send_json({"type": "event", **event})
                after_seq = max(after_seq, int(event.get("seq", 0)))

            state = await asyncio.to_thread(GeoEventBus.get_state, audit_id)
            if state.get("status") in {"completed", "failed"}:
                report = await asyncio.to_thread(GeoEventBus.get_report, audit_id)
                await websocket.send_json(
                    {
                        "type": "final",
                        "audit_id": audit_id,
                        "status": state["status"],
                        "report": report,
                    }
                )
                return
            await asyncio.sleep(0.5)
    except WebSocketDisconnect:
        return


@router.post("/standalone", status_code=202)
async def start_standalone_geo_audit(config: GeoAuditConfig) -> dict:
    audit_id = str(uuid.uuid4())
    start_url = str(config.url)
    task_args = (audit_id, start_url, config.max_pages, False)
    if STANDALONE_CELERY_AVAILABLE:
        try:
            await asyncio.to_thread(run_standalone_audit.delay, *task_args)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=503, detail=f"dispatch failed: {exc}") from exc
    else:
        await asyncio.to_thread(run_standalone_audit, *task_args)
    return {"audit_id": audit_id, "status": "started", "message": "standalone GEO audit started"}


__all__ = ["router"]
