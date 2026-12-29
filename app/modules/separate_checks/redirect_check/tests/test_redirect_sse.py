"""Tests for SSE event streaming: catch-up, Last-Event-ID resume, heartbeat."""
from __future__ import annotations

import asyncio
import json

import pytest
from unittest.mock import AsyncMock, MagicMock

from app.modules.separate_checks.redirect_check.sse import _format_sse_event, sse_event_stream


def _make_redis(events: list[dict]):
    redis = MagicMock()
    pubsub = _make_pubsub()
    redis.pubsub = MagicMock(return_value=pubsub)

    async def _lrange(key, start, end):
        return [json.dumps(e) for e in events[start:]]

    redis.lrange = AsyncMock(side_effect=_lrange)
    return redis


def _make_pubsub():
    pubsub = MagicMock()
    pubsub.subscribe = AsyncMock()
    pubsub.get_message = AsyncMock(return_value=None)
    pubsub.unsubscribe = AsyncMock()
    pubsub.close = AsyncMock()
    return pubsub


@pytest.mark.asyncio
async def test_catchup_emits_stored_events():
    events = [
        {"event": "url_checked", "data": {"url": "https://a.com", "state": "ok"}},
        {"event": "completed", "data": {"total_checked": 1}},
    ]
    redis = _make_redis(events)
    collected = []
    async for chunk in sse_event_stream("audit-1", redis, max_poll_failures=1, poll_interval=0.01):
        collected.append(chunk)
        if "close" in chunk:
            break
    assert any("url_checked" in c for c in collected)
    assert any("completed" in c for c in collected)


@pytest.mark.asyncio
async def test_last_event_id_resumes_without_duplicates():
    events = [
        {"event": "url_checked", "data": {"url": "https://a.com", "state": "ok"}},
        {"event": "url_checked", "data": {"url": "https://b.com", "state": "ok"}},
        {"event": "completed", "data": {"total_checked": 2}},
    ]
    redis = _make_redis(events)
    # Resume from event index 1 -> should skip the first event.
    collected = []
    async for chunk in sse_event_stream("audit-1", redis, last_event_id=1, max_poll_failures=1, poll_interval=0.01):
        collected.append(chunk)
        if "close" in chunk:
            break
    # The first url_checked should NOT appear (resumed past it).
    joined = "".join(collected)
    assert "https://a.com" not in joined
    assert "https://b.com" in joined


@pytest.mark.asyncio
async def test_heartbeat_emitted_on_quiet_connection():
    redis = _make_redis([])
    redis.lrange = AsyncMock(return_value=[])
    pubsub = _make_pubsub()
    pubsub.get_message = AsyncMock(return_value=None)
    redis.pubsub = MagicMock(return_value=pubsub)
    # Use a very short heartbeat interval so it fires quickly.
    collected = []
    async for chunk in sse_event_stream(
        "audit-1", redis, max_poll_failures=1, poll_interval=0.01, heartbeat_interval=0.0
    ):
        collected.append(chunk)
        if "close" in chunk or "idle" in chunk:
            break
    joined = "".join(collected)
    assert ": redirect-check heartbeat" in joined or "idle" in joined


@pytest.mark.asyncio
async def test_format_sse_event():
    ev = {"event": "url_checked", "data": {"url": "x"}}
    out = _format_sse_event(ev)
    assert out.startswith("data: ")
    assert "url_checked" in out
    assert out.endswith("\n\n")