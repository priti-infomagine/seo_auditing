"""Celery task and inline fallback for GEO audits."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.core.logger import logger
from app.modules.category_check.geo.db_models.audit_db import (
    GeoAuditRecord,
    GeoAuditStatus,
)
from app.modules.category_check.geo.events import GeoEventBus
from app.modules.category_check.geo.service import GeoAuditService

try:
    from app.shared.tasks.celery_app import celery_app

    CELERY_AVAILABLE = True
except ImportError:
    celery_app = None
    CELERY_AVAILABLE = False


async def _persist_record(
    audit_id: str,
    start_url: str,
    status: GeoAuditStatus,
    report: dict[str, Any],
    started_at: datetime,
    completed_at: datetime,
    error_message: str | None,
) -> None:
    from app.core.database import async_session_factory

    async with async_session_factory() as session:
        record = await session.get(GeoAuditRecord, audit_id)
        if record is None:
            record = GeoAuditRecord(audit_id=audit_id, start_url=start_url, status=status)
            session.add(record)
        record.start_url = start_url
        record.status = status
        record.started_at = started_at
        record.completed_at = completed_at
        record.total_pages = int(report.get("coverage", {}).get("pages_discovered", 0))
        record.pages_done = int(report.get("coverage", {}).get("pages_analyzed", 0))
        record.pages_failed = int(report.get("coverage", {}).get("pages_failed", 0))
        record.error_message = error_message
        record.set_report(report)
        await session.commit()


def _persist(
    audit_id: str,
    start_url: str,
    status: GeoAuditStatus,
    report: dict[str, Any],
    started_at: datetime,
    completed_at: datetime,
    error_message: str | None,
) -> str | None:
    try:
        from app.shared.tasks.db import run_async

        run_async(
            _persist_record(
                audit_id,
                start_url,
                status,
                report,
                started_at,
                completed_at,
                error_message,
            )
        )
    except Exception as exc:
        logger.error(
            "GEO audit DB persistence failed for %s: %s",
            audit_id,
            exc,
            exc_info=True,
        )
        return f"{type(exc).__name__}: {exc}"
    return None


def run_audit_inline(
    audit_id: str,
    start_url: str,
    max_pages: int = 100,
    location_code: int = 2840,
    language_code: str = "en",
) -> str:
    """Run a GEO audit and publish lifecycle events directly to Redis."""
    started_at = datetime.now(timezone.utc)
    GeoEventBus.set_state(
        audit_id,
        status="running",
        start_url=start_url,
        stage="starting",
        total_pages=max_pages,
        pages_done=0,
        pages_failed=0,
        started_at=started_at.isoformat(),
    )
    GeoEventBus.emit(
        audit_id,
        "audit_started",
        {"start_url": start_url, "max_pages": max_pages},
    )

    def publish(event_type: str, payload: dict[str, Any]) -> None:
        state_fields: dict[str, Any] = {"stage": event_type}
        if "pages_done" in payload:
            state_fields["pages_done"] = payload["pages_done"]
        if "total_pages" in payload:
            state_fields["total_pages"] = payload["total_pages"]
        if event_type == "crawl_completed":
            state_fields["total_pages"] = payload.get("pages_done", 0)
        GeoEventBus.set_state(audit_id, **state_fields)
        GeoEventBus.emit(audit_id, event_type, payload)

    error_message = None
    try:
        report = GeoAuditService().run_audit(
            start_url=start_url,
            max_pages=max_pages,
            location_code=location_code,
            language_code=language_code,
            on_event=publish,
        )
        report.update(
            {
                "audit_id": audit_id,
                "status": "completed",
                "started_at": started_at.isoformat(),
                "persistence": {"status": "saved"},
            }
        )
        status = GeoAuditStatus.COMPLETED
    except Exception as exc:
        logger.exception("GEO audit failed for %s", audit_id)
        error_message = f"{type(exc).__name__}: {exc}"
        report = {
            "audit_id": audit_id,
            "start_url": start_url,
            "status": "failed",
            "error": error_message,
            "started_at": started_at.isoformat(),
            "persistence": {"status": "saved"},
        }
        status = GeoAuditStatus.FAILED

    completed_at = datetime.now(timezone.utc)
    report["completed_at"] = completed_at.isoformat()
    GeoEventBus.set_report(audit_id, report)
    persistence_error = _persist(
        audit_id,
        start_url,
        status,
        report,
        started_at,
        completed_at,
        error_message,
    )
    if persistence_error:
        report["persistence"] = {"status": "failed", "error": persistence_error}
        GeoEventBus.set_report(audit_id, report)
        GeoEventBus.emit(
            audit_id,
            "persistence_failed",
            {"error": persistence_error},
        )

    GeoEventBus.emit(
        audit_id,
        "audit_completed" if status == GeoAuditStatus.COMPLETED else "audit_failed",
        {"error": error_message, "score": report.get("score")},
    )
    GeoEventBus.set_state(
        audit_id,
        status=status.value,
        stage=status.value,
        error=error_message,
        completed_at=completed_at.isoformat(),
    )
    return audit_id


if CELERY_AVAILABLE:

    @celery_app.task(name="geo_audit.run_audit")
    def run_audit(
        audit_id: str,
        start_url: str,
        max_pages: int = 100,
        location_code: int = 2840,
        language_code: str = "en",
    ) -> str:
        """Celery entry point for a GEO audit."""
        return run_audit_inline(
            audit_id,
            start_url,
            max_pages=max_pages,
            location_code=location_code,
            language_code=language_code,
        )

else:

    def run_audit(
        audit_id: str,
        start_url: str,
        max_pages: int = 100,
        location_code: int = 2840,
        language_code: str = "en",
    ) -> str:
        return run_audit_inline(
            audit_id,
            start_url,
            max_pages=max_pages,
            location_code=location_code,
            language_code=language_code,
        )


__all__ = ["CELERY_AVAILABLE", "run_audit", "run_audit_inline"]
