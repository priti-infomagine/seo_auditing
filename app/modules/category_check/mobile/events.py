"""
MobileEventBus — Redis-backed event/publish system for the mobile audit pipeline.

Redis is the single source of truth for counters, audit state, and event
streams. Keys use the ``mobile:`` prefix so mobile audits never collide
with core_seo / content / geo audits.

Keys:
    mobile:events:{audit_id}         — Redis Stream (XADD, maxlen=5000, TTL=3600)
    mobile:audit:{audit_id}:counters — Hash of counter → int (TTL=3600)
    mobile:audit:{audit_id}:state    — Hash of audit state fields (TTL=3600)
    mobile:audit:{audit_id}:pages    — Hash of url → JSON page state (TTL=3600)
"""
from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from app.core.logger import logger

REDIS_TTL_SECONDS = 3600
_REDIS_PREFIX = "mobile:audit"

_DEFAULT_COUNTERS = {
    "pages_discovered": 0,
    "pages_crawled": 0,
    "pages_parsed": 0,
    "pages_failed": 0,
    "rules_passed": 0,
    "rules_failed": 0,
    "rules_total": 0,
    "event_seq": 0,
}

_SEQ_COUNTER_KEY = "event_seq"
_redis_client: Any = None


def _get_sync_redis() -> Any:
    global _redis_client
    if _redis_client is not None:
        return _redis_client
    try:
        from redis import Redis as SyncRedis
        from app.core.config import settings

        _redis_client = SyncRedis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_timeout=3,
            socket_connect_timeout=3,
        )
        return _redis_client
    except Exception:
        return None


def _redis_key(audit_id: str, suffix: str = "") -> str:
    base = f"{_REDIS_PREFIX}:{audit_id}"
    if suffix:
        base = f"{base}:{suffix}"
    return base


def _redis_hgetall_sync(audit_id: str, suffix: str) -> dict[str, str]:
    client = _get_sync_redis()
    if client is None:
        return {}
    try:
        return client.hgetall(_redis_key(audit_id, suffix)) or {}
    except Exception as exc:
        logger.debug("MobileEventBus Redis hgetall failed: %s", exc)
        return {}


def _redis_hget_sync(audit_id: str, suffix: str, field: str) -> str | None:
    client = _get_sync_redis()
    if client is None:
        return None
    try:
        return client.hget(_redis_key(audit_id, suffix), field)
    except Exception as exc:
        logger.debug("MobileEventBus Redis hget failed: %s", exc)
        return None


def _redis_hset_sync(audit_id: str, suffix: str, mapping: dict[str, Any]) -> None:
    client = _get_sync_redis()
    if client is None:
        return
    try:
        flattened: dict[str, str] = {}
        for f, v in mapping.items():
            if isinstance(v, bool):
                flattened[f] = str(v)
            elif isinstance(v, (str, int, float)):
                flattened[f] = str(v)
            else:
                flattened[f] = json.dumps(v, default=str)
        key = _redis_key(audit_id, suffix)
        client.hset(key, mapping=flattened)
        client.expire(key, REDIS_TTL_SECONDS)
    except Exception as exc:
        logger.debug("MobileEventBus Redis hset failed: %s", exc)


def _redis_hincrby_sync(audit_id: str, suffix: str, field: str, amount: int = 1) -> int:
    client = _get_sync_redis()
    if client is None:
        return 0
    try:
        key = _redis_key(audit_id, suffix)
        val = client.hincrby(key, field, amount)
        client.expire(key, REDIS_TTL_SECONDS)
        return val
    except Exception as exc:
        logger.debug("MobileEventBus Redis hincrby failed: %s", exc)
        return 0


def _redis_delete_sync(audit_id: str, *suffixes: str) -> None:
    client = _get_sync_redis()
    if client is None:
        return
    try:
        keys = [f"{_REDIS_PREFIX}:{audit_id}"]
        for s in suffixes:
            keys.append(f"{_REDIS_PREFIX}:{audit_id}:{s}")
        client.delete(*keys)
    except Exception as exc:
        logger.debug("MobileEventBus Redis delete failed: %s", exc)


class MobileEventBus:
    """Redis-backed event bus for mobile pipeline events."""

    _subscribers: dict[str, list[Callable]] = {}

    _COUNTER_KEY_MAP: dict[str, str] = {
        "page_completed": "pages_crawled",
        "page_failed": "pages_failed",
    }

    def __init__(self, redis_client: Any | None = None):
        self._redis = redis_client

    @classmethod
    def reset_counters(cls, audit_id: str) -> None:
        _redis_hset_sync(audit_id, "counters", {k: v for k, v in _DEFAULT_COUNTERS.items()})

    @classmethod
    def get_counters(cls, audit_id: str) -> dict[str, int]:
        raw = _redis_hgetall_sync(audit_id, "counters")
        if raw:
            return {k: int(v) if v else 0 for k, v in raw.items()}
        return dict(_DEFAULT_COUNTERS)

    @classmethod
    def increment(cls, audit_id: str, key: str, amount: int = 1) -> int:
        return _redis_hincrby_sync(audit_id, "counters", key, amount)

    @classmethod
    def set_audit_state(cls, audit_id: str, **fields: Any) -> None:
        _redis_hset_sync(audit_id, "state", fields)

    @classmethod
    def get_audit_state(cls, audit_id: str) -> dict[str, Any]:
        raw = _redis_hgetall_sync(audit_id, "state")
        if raw:
            state: dict[str, Any] = {}
            for k, v in raw.items():
                try:
                    state[k] = json.loads(v) if v else None
                except (json.JSONDecodeError, TypeError):
                    state[k] = v
            return state
        return {}

    @classmethod
    def clear_audit_state(cls, audit_id: str) -> None:
        _redis_delete_sync(audit_id, "counters", "state", "pages")
        client = _get_sync_redis()
        if client is not None:
            try:
                client.delete(f"mobile:events:{audit_id}")
            except Exception as exc:
                logger.debug("MobileEventBus Redis stream delete failed: %s", exc)

    @classmethod
    def set_page_state(cls, audit_id: str, url: str, state: dict[str, Any]) -> None:
        _redis_hset_sync(audit_id, "pages", {url: json.dumps(state, default=str)})

    @classmethod
    def get_page_state(cls, audit_id: str, url: str) -> dict[str, Any]:
        raw = _redis_hget_sync(audit_id, "pages", url)
        if raw:
            try:
                return json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                return {}
        return {}

    @classmethod
    def get_all_page_states(cls, audit_id: str) -> dict[str, dict[str, Any]]:
        raw = _redis_hgetall_sync(audit_id, "pages")
        states: dict[str, dict[str, Any]] = {}
        for url, json_str in raw.items():
            try:
                states[url] = json.loads(json_str) if json_str else {}
            except (json.JSONDecodeError, TypeError):
                states[url] = {}
        return states

    def subscribe(self, audit_id: str, callback: Callable) -> None:
        self._subscribers.setdefault(audit_id, []).append(callback)

    def subscribe_all(self, callback: Callable) -> None:
        self._subscribers.setdefault("__all__", []).append(callback)

    def unsubscribe(self, audit_id: str, callback: Callable) -> None:
        subs = self._subscribers.get(audit_id, [])
        if callback in subs:
            subs.remove(callback)

    def emit(
        self,
        event_type: str,
        audit_id: str,
        url: str = "",
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        event_data = data or {}
        if not url and event_data.get("url"):
            url = event_data["url"]

        seq = _redis_hincrby_sync(audit_id, "counters", _SEQ_COUNTER_KEY, 1)
        event = {
            "event_type": event_type,
            "audit_id": audit_id,
            "url": url,
            "data": event_data,
            "seq": seq,
            "timestamp": __import__("datetime").datetime.utcnow().isoformat(),
        }

        et = event["event_type"]
        counter_key = self._COUNTER_KEY_MAP.get(et)
        if counter_key:
            self.increment(audit_id, counter_key)
        if et == "page_failed":
            self.increment(audit_id, "pages_failed")
        if et == "rule_checked":
            if event_data.get("passed"):
                self.increment(audit_id, "rules_passed")
            else:
                self.increment(audit_id, "rules_failed")
            self.increment(audit_id, "rules_total")

        self._emit_to_redis(event)
        self._dispatch(event)
        return event

    def _dispatch(self, event: dict[str, Any]) -> None:
        callbacks: list[Callable] = []
        callbacks.extend(self._subscribers.get("__all__", []))
        callbacks.extend(self._subscribers.get(event.get("audit_id", ""), []))
        for cb in callbacks:
            try:
                cb(event)
            except Exception as exc:
                logger.warning("MobileEventBus subscriber error: %s", exc)

    def _emit_to_redis(self, event: dict[str, Any]) -> None:
        client = _get_sync_redis()
        if client is None:
            return
        try:
            stream_key = f"mobile:events:{event['audit_id']}"
            client.xadd(stream_key, {"event": json.dumps(event, default=str)}, maxlen=5000)
            client.expire(stream_key, REDIS_TTL_SECONDS)
        except Exception as exc:
            logger.debug("MobileEventBus Redis emit failed: %s", exc)

    @classmethod
    def get_events_for_audit(cls, audit_id: str) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        client = _get_sync_redis()
        if client is None:
            return events
        try:
            stream_key = f"mobile:events:{audit_id}"
            entries = client.xrange(stream_key, count=5000)
            for _id, fields in entries:
                raw = fields.get("event", "")
                if raw:
                    try:
                        events.append(json.loads(raw))
                    except (json.JSONDecodeError, TypeError):
                        pass
        except Exception as exc:
            logger.debug("MobileEventBus Redis xrange failed: %s", exc)
        return events


__all__ = [
    "MobileEventBus",
    "REDIS_TTL_SECONDS",
]
