"""
MobileAuditCheck SQLAlchemy model for persisting mobile audit results.

Mirrors core_seo.db_models.audit_db.AuditCheck but for the mobile-friendly
category, with extra site-level fields (site_score, coverage).
Uses a write-behind policy: Redis is the fast buffer, DB updated asynchronously.
"""
from __future__ import annotations

import enum
import json
from datetime import datetime
from typing import Any

from sqlalchemy import Column, DateTime, Enum, Float, Integer, String, Text, func

from app.core.database import Base


class MobileAuditStatus(str, enum.Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class MobileAuditCheck(Base):
    """Persisted record of a mobile-friendly audit.

    Attributes:
        audit_id: Unique identifier (primary key).
        start_url: The seed URL the audit started from.
        status: Current audit status.
        total_pages: Number of pages discovered.
        crawled_pages: Number of pages successfully crawled/rendered.
        pages_failed: Number of pages that failed.
    rules_passed / rules_failed / pass_percentage: rule aggregates.
    coverage: evaluated / total pages.
    started_at / completed_at: timestamps.
    report_json: serialized full audit report (pages + site summary).
    error_message: error details if the audit failed.
    """

    __tablename__ = "mobile_audit_checks"

    __table_args__ = {"extend_existing": True, "sqlite_autoincrement": False}

    audit_id: str = Column(String(64), primary_key=True, index=True)
    start_url: str = Column(String(2048), nullable=False, index=True)
    status: MobileAuditStatus = Column(
        Enum(MobileAuditStatus, name="mobile_audit_status"),
        default=MobileAuditStatus.PENDING,
        nullable=False,
    )
    total_pages: int = Column(Integer, default=0, nullable=False)
    crawled_pages: int = Column(Integer, default=0, nullable=False)
    pages_failed: int = Column(Integer, default=0, nullable=False)
    rules_passed: int = Column(Integer, default=0, nullable=False)
    rules_failed: int = Column(Integer, default=0, nullable=False)
    pass_percentage: float = Column(Float, default=0.0, nullable=False)
    coverage: float = Column(Float, default=0.0, nullable=False)
    started_at: datetime = Column(DateTime(timezone=True), default=func.now(), nullable=False)
    completed_at: datetime | None = Column(DateTime(timezone=True), nullable=True)
    report_json: str | None = Column(Text, nullable=True)
    error_message: str | None = Column(Text, nullable=True)

    def __repr__(self) -> str:
        return (
            f"<MobileAuditCheck audit_id={self.audit_id!r} status={self.status!r} "
            f"coverage={self.coverage}>"
        )

    def set_report(self, report: dict[str, Any]) -> None:
        self.report_json = json.dumps(report, default=str)

    def get_report(self) -> dict[str, Any] | None:
        if not self.report_json:
            return None
        try:
            return json.loads(self.report_json)
        except (json.JSONDecodeError, TypeError):
            return None

    def mark_completed(
        self,
        rules_passed: int = 0,
        rules_failed: int = 0,
        pass_percentage: float = 0.0,
        crawled_pages: int = 0,
        total_pages: int = 0,
        pages_failed: int = 0,
        coverage: float = 0.0,
        report: dict[str, Any] | None = None,
        completed_at: datetime | None = None,
    ) -> None:
        self.status = MobileAuditStatus.COMPLETED
        self.rules_passed = rules_passed
        self.rules_failed = rules_failed
        self.pass_percentage = pass_percentage
        self.crawled_pages = crawled_pages
        self.total_pages = total_pages
        self.pages_failed = pages_failed
        self.coverage = coverage
        self.completed_at = completed_at if completed_at is not None else func.now()
        if report is not None:
            self.set_report(report)

    def mark_failed(self, error_message: str) -> None:
        self.status = MobileAuditStatus.FAILED
        self.error_message = error_message
        self.completed_at = func.now()

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "start_url": self.start_url,
            "status": self.status.value if self.status else None,
            "total_pages": self.total_pages or 0,
            "crawled_pages": self.crawled_pages or 0,
            "pages_failed": self.pages_failed or 0,
            "rules_passed": self.rules_passed or 0,
            "rules_failed": self.rules_failed or 0,
            "pass_percentage": self.pass_percentage or 0.0,
            "coverage": self.coverage or 0.0,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "error_message": self.error_message,
        }


__all__ = ["MobileAuditCheck", "MobileAuditStatus"]
