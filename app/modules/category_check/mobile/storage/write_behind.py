"""
Write-behind store for mobile audit persistence.

Redis is the primary write target (fast, TTL). The DB is updated
asynchronously via a write-behind policy.
"""
from __future__ import annotations

import datetime
import json
import threading
from typing import Any

from app.core.logger import logger

from ..db_models.audit_db import MobileAuditCheck, MobileAuditStatus
from ..events import MobileEventBus, _redis_key, REDIS_TTL_SECONDS

REDIS_AUDIT_TTL_SECONDS: int = REDIS_TTL_SECONDS


class WriteBehindStore:
    """Buffers mobile audit state in Redis and flushes to DB asynchronously."""

    def __init__(
        self,
        flush_interval: float = 30.0,
        redis_ttl: int = REDIS_AUDIT_TTL_SECONDS,
    ):
        self._flush_interval = flush_interval
        self._redis_ttl = redis_ttl
        self._dirty_audits: set[str] = set()
        self._dirty_lock = threading.Lock()
        self._flush_thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    # ── Redis write (immediate, with TTL) ─────────────────────────────

    @classmethod
    def write_state(
        cls,
        audit_id: str,
        state: dict[str, Any],
    ) -> None:
        MobileEventBus.set_audit_state(audit_id, **state)

    @classmethod
    def write_result(
        cls,
        audit_id: str,
        page_result: Any,
    ) -> None:
        """Buffer a completed page result in Redis pages hash."""
        page_data = {
            "url": getattr(page_result, "url", ""),
            "page_id": getattr(page_result, "page_id", ""),
            "passed": getattr(page_result, "passed", 0),
            "failed": getattr(page_result, "failed", 0),
            "warned": getattr(page_result, "warned", 0),
            "not_evaluated": getattr(page_result, "not_evaluated", 0),
            "total_rules": getattr(page_result, "total_rules", 0),
            "page_score": getattr(page_result, "page_score", 0.0),
            "evaluated_count": getattr(page_result, "evaluated_count", 0),
            "total_count": getattr(page_result, "total_count", 0),
            "status": getattr(page_result, "status", "completed"),
            "rule_results": [
                (
                    r.to_dict()
                    if hasattr(r, "to_dict")
                    else {
                        "rule_id": getattr(r, "rule_id", ""),
                        "rule_name": getattr(r, "rule_name", ""),
                        "status": getattr(r, "status", ""),
                        "score": getattr(r, "score", None),
                        "details": getattr(r, "details", {}) or {},
                    }
                )
                for r in getattr(page_result, "rule_results", []) or []
            ],
            "timestamp": datetime.datetime.utcnow().isoformat(),
        }
        try:
            MobileEventBus.set_page_state(audit_id, page_data["url"], page_data)
        except Exception as exc:
            logger.debug("Mobile WriteBehindStore write_result failed: %s", exc)

    @classmethod
    def get_redis_ttl(cls) -> int:
        return REDIS_AUDIT_TTL_SECONDS

    # ── DB operations ────────────────────────────────────────────────

    def flush_audit_to_db(self, audit_id: str) -> bool:
        try:
            from app.shared.tasks.db import run_async
        except ImportError:
            logger.warning("Mobile WriteBehindStore: DB flush skipped (no run_async)")
            return False

        async def _do_flush():
            from app.core.database import async_session_factory

            async with async_session_factory() as session:
                try:
                    record = await self._upsert_audit_record(session, audit_id)
                    if record is None:
                        return False
                    await session.commit()
                    return True
                except Exception as exc:
                    await session.rollback()
                    logger.error("Mobile WriteBehindStore: DB flush failed for %s: %s", audit_id, exc)
                    return False

        try:
            return run_async(_do_flush())
        except Exception as exc:
            logger.error("Mobile WriteBehindStore: flush error for %s: %s", audit_id, exc)
            return False

    async def _upsert_audit_record(self, session: Any, audit_id: str) -> MobileAuditCheck | None:
        counters = MobileEventBus.get_counters(audit_id)
        state = MobileEventBus.get_audit_state(audit_id)
        if not state:
            return None

        report_state = state.get("report")
        try:
            report_dict = json.loads(report_state) if isinstance(report_state, str) else report_state
        except (json.JSONDecodeError, TypeError):
            report_dict = None

        result = await session.get(MobileAuditCheck, audit_id)
        if result is None:
            result = MobileAuditCheck(
                audit_id=audit_id,
                start_url=state.get("start_url", ""),
                status=MobileAuditStatus(state.get("status", MobileAuditStatus.RUNNING.value)),
            )
            session.add(result)
        else:
            result.start_url = state.get("start_url", result.start_url)
            if state.get("status"):
                result.status = MobileAuditStatus(state["status"])

        result.total_pages = counters.get("pages_discovered", state.get("total_pages", 0))
        result.crawled_pages = counters.get("pages_crawled", state.get("crawled_pages", 0))
        result.pages_failed = counters.get("pages_failed", 0)
        result.rules_passed = counters.get("rules_passed", 0)
        result.rules_failed = counters.get("rules_failed", 0)
        total_rules = counters.get("rules_total", 0)
        result.pass_percentage = round(result.rules_passed / total_rules * 100, 1) if total_rules else 0.0

        if state.get("status") == "completed" and report_dict:
            completed_at = None
            if report_dict.get("completed_at"):
                try:
                    completed_at = datetime.datetime.fromisoformat(report_dict["completed_at"].replace("Z", "+00:00"))
                except (ValueError, TypeError):
                    pass
            result.mark_completed(
                rules_passed=result.rules_passed,
                rules_failed=result.rules_failed,
                pass_percentage=result.pass_percentage,
                crawled_pages=result.crawled_pages,
                total_pages=result.total_pages,
                pages_failed=result.pages_failed,
                site_score=report_dict.get("site_score", 0.0),
                coverage=report_dict.get("coverage", 0.0),
                report=report_dict,
                completed_at=completed_at,
            )
        return result

    def mark_dirty(self, audit_id: str) -> None:
        with self._dirty_lock:
            self._dirty_audits.add(audit_id)

    def flush(self) -> int:
        with self._dirty_lock:
            dirty = self._dirty_audits.copy()
            self._dirty_audits.clear()
        flushed = 0
        for audit_id in dirty:
            if self.flush_audit_to_db(audit_id):
                flushed += 1
        return flushed

    def start_background_flush(self) -> None:
        if self._flush_thread is not None and self._flush_thread.is_alive():
            return
        self._stop_event.clear()
        self._flush_thread = threading.Thread(
            target=self._flush_loop, daemon=True, name="mobile-write-behind"
        )
        self._flush_thread.start()

    def _flush_loop(self) -> None:
        while not self._stop_event.wait(self._flush_interval):
            try:
                flushed = self.flush()
                if flushed > 0:
                    logger.info("Mobile WriteBehindStore: background flush completed (%d audits)", flushed)
            except Exception as exc:
                logger.warning("Mobile WriteBehindStore: background flush error: %s", exc)

    def stop(self) -> None:
        self._stop_event.set()
        if self._flush_thread is not None:
            self._flush_thread.join(timeout=10)
        self.flush()

    def __enter__(self):
        self.start_background_flush()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()


_default_store: WriteBehindStore | None = None
_store_lock = threading.Lock()


def get_write_behind_store() -> WriteBehindStore:
    global _default_store
    if _default_store is None:
        with _store_lock:
            if _default_store is None:
                _default_store = WriteBehindStore()
    return _default_store


async def get_audit_status_from_db(audit_id: str) -> dict[str, Any] | None:
    try:
        from app.core.database import async_session_factory
        from ..db_models.audit_db import MobileAuditCheck
    except ImportError:
        return None
    async with async_session_factory() as session:
        record = await session.get(MobileAuditCheck, audit_id)
        if record is None:
            return None
        return record.to_dict()


__all__ = [
    "REDIS_AUDIT_TTL_SECONDS",
    "WriteBehindStore",
    "get_write_behind_store",
    "get_audit_status_from_db",
]
