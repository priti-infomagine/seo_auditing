"""Celery task + inline fallback for the standalone GEO check service."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.core.logger import logger
from app.modules.category_check.geo.db_models.audit_db import (
    GeoAuditRecord,
    GeoAuditStatus,
)
from app.modules.category_check.geo.events import GeoEventBus
from app.modules.category_check.geo.geo_check_service import GeoCheckService

try:
    from app.modules.category_check.geo.tasks import _persist
except Exception:  # noqa: BLE001
    _persist = None  # type: ignore

try:
    from app.shared.tasks.celery_app import celery_app

    CELERY_AVAILABLE = True
except ImportError:
    celery_app = None
    CELERY_AVAILABLE = False


def run_standalone_inline(audit_id: str, start_url: str, max_pages: int = 100, use_playwright: bool = False) -> str:
    started_at = datetime.now(timezone.utc)
    GeoEventBus.set_state(
        audit_id, status="running", start_url=start_url, stage="starting",
        total_pages=max_pages, pages_done=0, pages_failed=0,
        started_at=started_at.isoformat(),
    )
    GeoEventBus.emit(audit_id, "audit_started", {"start_url": start_url, "max_pages": max_pages})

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
        report = GeoCheckService(max_pages=max_pages).run_audit(
            start_url, on_event=publish
        )
        report.update({"audit_id": audit_id, "status": "completed", "started_at": started_at.isoformat()})
        status = GeoAuditStatus.COMPLETED
    except Exception as exc:  # noqa: BLE001
        logger.exception("Standalone GEO audit failed for %s", start_url)
        error_message = f"{type(exc).__name__}: {exc}"
        report = {"audit_id": audit_id, "start_url": start_url, "status": "failed",
                  "error": error_message, "started_at": started_at.isoformat()}
        status = GeoAuditStatus.FAILED

    completed_at = datetime.now(timezone.utc)
    report["completed_at"] = completed_at.isoformat()
    GeoEventBus.set_report(audit_id, report)

    try:
        out_dir = Path("reports") / "geo_standalone"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"{audit_id}.md").write_text(report.get("report_markdown", ""), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

    if _persist is not None:
        _persist(audit_id, start_url, status, report, started_at, completed_at, error_message)

    GeoEventBus.emit(
        audit_id,
        "audit_completed" if status == GeoAuditStatus.COMPLETED else "audit_failed",
        {"error": error_message, "score": report.get("score")},
    )
    GeoEventBus.set_state(audit_id, status=status.value, stage=status.value,
                          error=error_message, completed_at=completed_at.isoformat())
    return audit_id


if CELERY_AVAILABLE:

    @celery_app.task(name="geo_standalone.run_audit")
    def run_audit(audit_id: str, start_url: str, max_pages: int = 100, use_playwright: bool = False) -> str:
        return run_standalone_inline(audit_id, start_url, max_pages=max_pages, use_playwright=use_playwright)

else:

    def run_audit(audit_id: str, start_url: str, max_pages: int = 100, use_playwright: bool = False) -> str:
        return run_standalone_inline(audit_id, start_url, max_pages=max_pages, use_playwright=use_playwright)


__all__ = ["CELERY_AVAILABLE", "run_audit", "run_standalone_inline"]