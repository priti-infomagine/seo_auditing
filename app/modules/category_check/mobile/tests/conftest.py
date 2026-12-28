"""
Fixtures and helpers for the mobile rule / collector tests.
"""
from __future__ import annotations

import fakeredis
import pytest
import redis as _redis

from app.modules.category_check.mobile.models import (
    CollectedData,
    CssSheet,
    RawFetch,
)


@pytest.fixture(autouse=True)
def _use_fakeredis():
    """Route :class:`MobileEventBus` at an in-memory fakeredis instance so
    pipeline tests run without a live Redis server."""
    _redis.Redis = fakeredis.FakeRedis
    from app.modules.category_check.mobile import events as _events

    _events._redis_client = None
    yield
    _events._redis_client = None


def _sheet(
    url: str = "https://example.com/a.css",
    content: str = "",
    content_hash: str = "h",
    media: str = "",
    imported: bool = False,
    width_query_count: int = 0,
    evaluated: bool = True,
    error: str | None = None,
) -> CssSheet:
    return CssSheet(
        url=url,
        content_hash=content_hash,
        media=media,
        content=content,
        imported=imported,
        width_query_count=width_query_count,
        error=error,
        evaluated=evaluated,
    )


@pytest.fixture
def collected_data():
    """Build a :class:`CollectedData` with sensible defaults, overridable via kwargs."""

    def build(**overrides):
        kwargs = {
            "url": "https://example.com/p",
            "page_id": "audit:https://example.com/p",
            "audit_id": "audit",
            "desktop": RawFetch(
                url="https://example.com/p",
                ua="desktop",
                html="<html></html>",
                evaluated=True,
            ),
            "mobile": RawFetch(
                url="https://example.com/p",
                ua="smartphone",
                html="<html></html>",
                evaluated=True,
            ),
        }
        kwargs.update(overrides)
        return CollectedData(**kwargs)

    return build
