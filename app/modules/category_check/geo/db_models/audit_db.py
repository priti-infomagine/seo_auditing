"""Persisted GEO audit report model."""
from __future__ import annotations

import enum
import json
from datetime import datetime
from typing import Any

from sqlalchemy import Column, DateTime, Enum, Integer, String, Text, func

from app.core.database import Base


class GeoAuditStatus(str, enum.Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class GeoAuditRecord(Base):
    """Historical record for a GEO audit and its complete report."""

    __tablename__ = "geo_audit_checks"
    __table_args__ = {"extend_existing": True}

    audit_id: str = Column(String(64), primary_key=True, index=True)
    start_url: str = Column(String(2048), nullable=False, index=True)
    status: GeoAuditStatus = Column(
        Enum(GeoAuditStatus, name="geo_audit_status"),
        default=GeoAuditStatus.PENDING,
        nullable=False,
    )
    total_pages: int = Column(Integer, default=0, nullable=False)
    pages_done: int = Column(Integer, default=0, nullable=False)
    pages_failed: int = Column(Integer, default=0, nullable=False)
    started_at: datetime = Column(DateTime(timezone=True), default=func.now(), nullable=False)
    completed_at: datetime | None = Column(DateTime(timezone=True), nullable=True)
    report_json: str | None = Column(Text, nullable=True)
    error_message: str | None = Column(Text, nullable=True)

    def set_report(self, report: dict[str, Any]) -> None:
        self.report_json = json.dumps(report, default=str)

    def get_report(self) -> dict[str, Any] | None:
        if not self.report_json:
            return None
        try:
            report = json.loads(self.report_json)
        except (json.JSONDecodeError, TypeError):
            return None
        return report if isinstance(report, dict) else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "start_url": self.start_url,
            "status": self.status.value if self.status else None,
            "total_pages": self.total_pages or 0,
            "pages_done": self.pages_done or 0,
            "pages_failed": self.pages_failed or 0,
            "error": self.error_message,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
        }
