"""Redis-backed progress and report storage for GEO audits."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from app.core.logger import logger

REDIS_TTL_SECONDS = 3600
_redis_client: Any = None


def _get_sync_redis() -> Any:
    global _redis_client
    if _redis_client is not None:
        return _redis_client
    try:
        from redis import Redis

        from app.core.config import settings

        _redis_client = Redis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_timeout=3,
            socket_connect_timeout=3,
        )
    except Exception as exc:
        logger.warning("GEO event Redis client initialization failed: %s", exc)
        return None
    return _redis_client


def _state_key(audit_id: str) -> str:
    return f"geo:audit:{audit_id}:state"


def _report_key(audit_id: str) -> str:
    return f"geo:audit:{audit_id}:report"


def _events_key(audit_id: str) -> str:
    return f"geo:events:{audit_id}"


def _seq_key(audit_id: str) -> str:
    return f"geo:audit:{audit_id}:seq"


class GeoEventBus:
    """Stores cross-process audit state, reports, and ordered events in Redis."""

    @classmethod
    def initialize(cls, audit_id: str, start_url: str) -> None:
        client = _get_sync_redis()
        if client is None:
            return
        try:
            client.delete(
                _state_key(audit_id),
                _report_key(audit_id),
                _events_key(audit_id),
                _seq_key(audit_id),
            )
        except Exception as exc:
            logger.warning("GEO Redis initialization failed for %s: %s", audit_id, exc)
        cls.set_state(
            audit_id,
            status="queued",
            start_url=start_url,
            stage="queued",
            total_pages=0,
            pages_done=0,
            pages_failed=0,
        )

    @classmethod
    def set_state(cls, audit_id: str, **fields: Any) -> None:
        client = _get_sync_redis()
        if client is None:
            return
        try:
            values = {
                key: value
                if isinstance(value, (str, int, float, bool))
                else json.dumps(value, default=str)
                for key, value in fields.items()
                if value is not None
            }
            if values:
                key = _state_key(audit_id)
                client.hset(key, mapping=values)
                client.expire(key, REDIS_TTL_SECONDS)
        except Exception as exc:
            logger.warning("GEO Redis state write failed for %s: %s", audit_id, exc)

    @classmethod
    def get_state(cls, audit_id: str) -> dict[str, Any]:
        client = _get_sync_redis()
        if client is None:
            return {}
        try:
            raw = client.hgetall(_state_key(audit_id)) or {}
        except Exception as exc:
            logger.warning("GEO Redis state read failed for %s: %s", audit_id, exc)
            return {}
        state: dict[str, Any] = {}
        for key, value in raw.items():
            try:
                state[key] = json.loads(value)
            except (json.JSONDecodeError, TypeError):
                state[key] = value
        return state

    @classmethod
    def set_report(cls, audit_id: str, report: dict[str, Any]) -> None:
        client = _get_sync_redis()
        if client is None:
            return
        try:
            client.setex(
                _report_key(audit_id),
                REDIS_TTL_SECONDS,
                json.dumps(report, default=str),
            )
        except Exception as exc:
            logger.warning("GEO Redis report write failed for %s: %s", audit_id, exc)

    @classmethod
    def get_report(cls, audit_id: str) -> dict[str, Any] | None:
        client = _get_sync_redis()
        if client is None:
            return None
        try:
            raw = client.get(_report_key(audit_id))
        except Exception as exc:
            logger.warning("GEO Redis report read failed for %s: %s", audit_id, exc)
            return None
        if not raw:
            return None
        try:
            report = json.loads(raw)
        except (json.JSONDecodeError, TypeError) as exc:
            logger.error("GEO Redis report is invalid for %s: %s", audit_id, exc)
            return None
        return report if isinstance(report, dict) else None

    @classmethod
    def emit(
        cls,
        audit_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        event = {
            "event_type": event_type,
            "audit_id": audit_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "payload": payload or {},
        }
        client = _get_sync_redis()
        if client is None:
            return event
        try:
            event["seq"] = client.incr(_seq_key(audit_id))
            key = _events_key(audit_id)
            client.xadd(
                key,
                {"event": json.dumps(event, default=str)},
                maxlen=5000,
                approximate=True,
            )
            for redis_key in (key, _seq_key(audit_id)):
                client.expire(redis_key, REDIS_TTL_SECONDS)
        except Exception as exc:
            logger.warning("GEO Redis event write failed for %s: %s", audit_id, exc)
        return event

    @classmethod
    def get_events(cls, audit_id: str, after_seq: int = 0) -> list[dict[str, Any]]:
        client = _get_sync_redis()
        if client is None:
            return []
        try:
            entries = client.xrange(_events_key(audit_id), count=5000)
        except Exception as exc:
            logger.warning("GEO Redis event read failed for %s: %s", audit_id, exc)
            return []
        events: list[dict[str, Any]] = []
        for _, fields in entries:
            raw = fields.get("event", "")
            if not raw:
                continue
            try:
                event = json.loads(raw)
            except (json.JSONDecodeError, TypeError) as exc:
                logger.warning("Ignoring malformed GEO event for %s: %s", audit_id, exc)
                continue
            if int(event.get("seq", 0)) > after_seq:
                events.append(event)
        return events
