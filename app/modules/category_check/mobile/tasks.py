"""
Celery / inline tasks for the mobile-friendly audit pipeline.

Static rules run inside the per-page crawl task and reuse its fetched HTML
+ CSS (only the second user-agent request is new). Rendering runs as a
separate task on the dedicated ``browser`` queue so it cannot block static
results. Collected data (HTML/CSS) is passed by page_id, never in task
messages.

All tasks are idempotent: upsert on (audit_id, page_id, rule_id).
"""
from __future__ import annotations

import asyncio
from typing import Any

from app.core.logger import logger

from .config import MobileConfig
from .pipeline import MobileAuditService

try:
    from app.shared.tasks.celery_app import celery_app

    CELERY_AVAILABLE = True
except ImportError:
    celery_app = None
    CELERY_AVAILABLE = False


def _run_async(coro):
    """Run an async coroutine synchronously (for sync Celery tasks)."""
    try:
        loop = asyncio.get_event_loop()
        if loop.is_closed():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


def run_audit_inline(
    start_url: str,
    page_urls: list[str],
    max_pages: int | None = None,
    audit_id: str | None = None,
    config: MobileConfig | None = None,
) -> str:
    """Run a full mobile audit inline (static + rendered per page, then finalize).

    Used internally by the Celery task. Not called directly from the router.
    """
    logger.info(
        "[mobile.run_audit_inline] start audit_id=%s start_url=%s max_pages=%s page_urls=%s",
        audit_id, start_url, max_pages, page_urls,
    )
    service = MobileAuditService(config=config or MobileConfig())
    result = _run_async(
        service.start_audit(
            start_url=start_url,
            page_urls=page_urls,
            audit_id=audit_id,
            max_pages=max_pages,
        )
    )
    logger.info(
        "[mobile.run_audit_inline] done audit_id=%s",
        audit_id,
    )
    return result


if CELERY_AVAILABLE:
    @celery_app.task(name="mobile.run_audit", bind=True, max_retries=3)
    def run_audit(
        self,
        start_url: str,
        page_urls: list[str],
        max_pages: int | None = None,
        audit_id: str | None = None,
    ) -> str:
        """Celery task: run a full mobile audit asynchronously.

        Dispatched to the crawler queue. Runs the full audit (static crawl +
        browser render + finalize) for all pages in the audit.
        """
        logger.info(
            "[mobile.run_audit] received audit_id=%s start_url=%s max_pages=%s page_urls=%s",
            audit_id, start_url, max_pages, page_urls,
        )
        return run_audit_inline(
            start_url=start_url,
            page_urls=page_urls,
            max_pages=max_pages,
            audit_id=audit_id,
        )
else:
    def run_audit(*args: Any, **kwargs: Any) -> str:
        """Placeholder when Celery is unavailable (router returns 503)."""
        return run_audit_inline(*args, **kwargs)


__all__ = [
    "CELERY_AVAILABLE",
    "run_audit",
    "run_audit_inline",
]
