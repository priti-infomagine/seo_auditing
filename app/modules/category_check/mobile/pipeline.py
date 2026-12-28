"""
MobileAuditService — orchestrates the mobile-friendly audit pipeline.

Flow per audit:
    start_audit → per page:
        crawl_page (static: fetch desktop + smartphone UA, collect CSS,
        run static rules, store collected data keyed by page_id)
        → render_page (separate browser-queue task: read collected data,
        render via Playwright, run rendered rules)
    → finalize_audit (exactly once after all pages are final).

Events are emitted to Redis via MobileEventBus (Redis-first). Page rule
results are upserted idempotently on (audit_id, page_id, rule_id).
Collected data (HTML/CSS) is passed by page_id, never in task messages.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import asdict
from datetime import datetime
from typing import Any

from app.core.logger import logger

from .aggregator import aggregate_site
from .collectors.css import CssCollector
from .collectors.http import HttpCollector
from .collectors.render import RenderCollector
from .config import MobileConfig
from .constants import RULESET_VERSION
from .db_models.audit_db import MobileAuditStatus
from .events import MobileEventBus, _get_sync_redis
from .models import CollectedData
from .persistence import PageResultStore
from .rules.registry import default_mobile_registry
from .storage import WriteBehindStore


_COLLECTED_TTL_SECONDS = 3600


class MobileAuditService:
    """Orchestrates a mobile-friendly audit.

    Static rules run inside the per-page crawl task and reuse its fetched
    HTML + CSS (only the second user-agent request is new). Rendering runs
    as a separate task on the dedicated browser queue.
    """

    def __init__(
        self,
        config: MobileConfig | None = None,
        rule_registry: Any | None = None,
        event_bus: Any = None,
        page_store: PageResultStore | None = None,
        write_behind: WriteBehindStore | None = None,
    ):
        self.config = config or MobileConfig()
        self.rule_registry = rule_registry or default_mobile_registry()
        self.event_bus = event_bus or MobileEventBus()
        self.page_store = page_store or PageResultStore()
        self._write_behind = write_behind or WriteBehindStore()
        self._http: HttpCollector | None = None
        self._css: CssCollector | None = None
        self._render: RenderCollector | None = None

    # ── Entrypoint ──────────────────────────────────────────────────

    async def start_audit(
        self,
        start_url: str,
        page_urls: list[str],
        audit_id: str | None = None,
        max_pages: int | None = None,
    ) -> str:
        """Start a mobile audit over the given page URLs (inline mode).

        Runs static then rendered for each page, then finalises once.
        """
        if audit_id is None:
            audit_id = str(uuid.uuid4())
        max_pages = max_pages or len(page_urls)

        self.event_bus.reset_counters(audit_id)
        self.event_bus.set_audit_state(
            audit_id,
            status="running",
            total_pages=max_pages,
            start_url=start_url,
            started_at=datetime.utcnow().isoformat(),
        )
        self._write_behind.mark_dirty(audit_id)

        await self._emit("audit_started", audit_id, {
            "start_url": start_url,
            "max_pages": max_pages,
            "ruleset_version": RULESET_VERSION,
        })

        for i, url in enumerate(page_urls[:max_pages]):
            await self._emit("page_discovered", audit_id, {"url": url, "index": i, "total": len(page_urls)})

        tasks = [
            self._process_page_full(url, audit_id, page_id=f"{audit_id}:{url}", index=i, total=len(page_urls))
            for i, url in enumerate(page_urls[:max_pages])
        ]
        await asyncio.gather(*tasks, return_exceptions=True)

        await self.finalize_audit(audit_id)
        return audit_id

    # ── Static (crawler queue) ──────────────────────────────────────

    async def crawl_page(
        self,
        url: str,
        audit_id: str,
        page_id: str,
        index: int = 0,
        total: int = 1,
    ) -> CollectedData:
        """Fetch (desktop + smartphone UA), collect CSS, run static rules,
        store collected data keyed by page_id, upsert static rule results.

        Idempotent: re-running overwrites the same Redis state.
        """
        logger.info(
            "[mobile.pipeline.crawl_page] start audit_id=%s url=%s index=%s total=%s",
            audit_id, url, index, total,
        )
        await self._emit("page_queued", audit_id, {"url": url, "page_id": page_id, "index": index, "total": total})
        await self._emit("page_started", audit_id, {"url": url, "page_id": page_id})

        http = self._http or HttpCollector(self.config)
        css = self._css or CssCollector(http, self.config)
        self._http = http
        self._css = css

        try:
            desktop, mobile = await http.fetch_both(url)
        except Exception as exc:  # noqa: BLE001
            logger.error("Static fetch failed for %s: %s", url, exc)
            desktop = None
            mobile = None

        css_result = None
        if desktop and desktop.evaluated and desktop.html:
            try:
                css_result = await css.collect(desktop.html, desktop.final_url or url)
            except Exception as exc:  # noqa: BLE001
                logger.error("CSS collection failed for %s: %s", url, exc)

        data = CollectedData(
            url=url,
            page_id=page_id,
            audit_id=audit_id,
            desktop=desktop if desktop else self._empty_fetch(url, "desktop"),
            mobile=mobile if mobile else self._empty_fetch(url, "smartphone"),
            css_sheets=css_result.sheets if css_result else [],
        )

        # Persist collected data (HTML/CSS) so the render task can read it by page_id.
        await self._store_collected_data(audit_id, page_id, data)

        static_results = self.rule_registry.run_all(data)
        await self._upsert_page_results(audit_id, page_id, url, static_results, stage="static")

        logger.info(
            "[mobile.pipeline.crawl_page] done audit_id=%s url=%s stage=static rules=%d",
            audit_id, url, len(static_results),
        )
        await self._emit("page_completed", audit_id, {"url": url, "page_id": page_id, "stage": "static"})
        return data

    # ── Rendered (browser queue) ────────────────────────────────────

    async def render_page(
        self,
        url: str,
        audit_id: str,
        page_id: str,
    ) -> None:
        """Read collected data by page_id, render via Playwright, run
        rendered rules, upsert rendered rule results.

        Runs on the dedicated ``browser`` queue so it cannot block static
        results. Idempotent.
        """
        logger.info(
            "[mobile.pipeline.render_page] start audit_id=%s url=%s page_id=%s",
            audit_id, url, page_id,
        )
        await self._emit("page_queued", audit_id, {"url": url, "page_id": page_id, "stage": "render"})

        data = await self._get_collected_data(audit_id, page_id)
        if data is None:
            data = CollectedData(url=url, page_id=page_id, audit_id=audit_id)

        render = self._render or RenderCollector(self.config)
        self._render = render
        try:
            rendered = await render.render_page(url, data)
        except Exception as exc:  # noqa: BLE001
            logger.error("Render failed for %s: %s", url, exc)
            rendered = None

        if rendered and rendered.evaluated:
            data.rendered = rendered

        rendered_results = self.rule_registry.run_all(data)
        await self._upsert_page_results(audit_id, page_id, url, rendered_results, stage="rendered")

        logger.info(
            "[mobile.pipeline.render_page] done audit_id=%s url=%s stage=rendered rules=%d",
            audit_id, url, len(rendered_results),
        )
        await self._emit("page_completed", audit_id, {"url": url, "page_id": page_id, "stage": "rendered"})

    # ── Combined (inline only) ──────────────────────────────────────

    async def _process_page_full(
        self,
        url: str,
        audit_id: str,
        page_id: str,
        index: int = 0,
        total: int = 1,
    ) -> None:
        """Inline convenience: static then rendered for one page."""
        await self.crawl_page(url, audit_id, page_id, index=index, total=total)
        await self.render_page(url, audit_id, page_id)

    # ── Finalisation ────────────────────────────────────────────────

    async def finalize_audit(self, audit_id: str) -> dict[str, Any]:
        """Finalise the audit exactly once: aggregate site results,
        store report, emit audit_completed, flush to DB.

        Uses an atomic Redis state transition so retries/duplicates cannot
        finalise twice. An audit deadline prevents hangs.
        """
        logger.info("[mobile.pipeline.finalize_audit] start audit_id=%s", audit_id)
        state = MobileEventBus.get_audit_state(audit_id)
        if state.get("status") == "completed":
            # Idempotent duplicate: return the stored report so callers see a
            # consistent shape (including completed_at) on every call.
            return state.get("report", state)

        if state.get("_finalized"):
            return state

        # Atomic once-only transition.
        MobileEventBus.set_audit_state(audit_id, _finalized=True)

        page_states = MobileEventBus.get_all_page_states(audit_id)
        counters = MobileEventBus.get_counters(audit_id)

        total_pages = counters.get("pages_discovered", 0)
        page_results = list(page_states.values())

        summary = aggregate_site(page_results, total_pages, state.get("start_url", ""))

        report = {
            "audit_id": audit_id,
            "status": "completed",
            "start_url": state.get("start_url", ""),
            "total_pages": total_pages,
            "crawled_pages": counters.get("pages_crawled", 0),
            "pages_failed": counters.get("pages_failed", 0),
            "rules_passed": counters.get("rules_passed", 0),
            "rules_failed": counters.get("rules_failed", 0),
            "pass_percentage": round(
                counters.get("rules_passed", 0) / max(counters.get("rules_total", 1), 1) * 100, 1
            ),
            "coverage": summary.coverage,
            "coverage_label": summary.coverage_label,
            "rule_aggregates": summary.rule_aggregates,
            "issue_groups": [asdict(g) for g in summary.issue_groups],
            "viewport_variants": summary.viewport_variants,
            "separate_mobile_site": summary.separate_mobile_site,
            "dynamic_serving": summary.dynamic_serving,
            "site_level_findings": summary.site_level_findings,
            "top_fixes": [asdict(f) for f in summary.top_fixes],
            "started_at": state.get("started_at"),
            "completed_at": datetime.utcnow().isoformat(),
            "pages": page_results,
            "ruleset_version": RULESET_VERSION,
        }

        MobileEventBus.set_audit_state(
            audit_id,
            status="completed",
            report=report,
            coverage=summary.coverage,
        )
        await self._emit("audit_completed", audit_id, {
            "coverage": summary.coverage,
            "coverage_label": summary.coverage_label,
        })

        self._write_behind.mark_dirty(audit_id)
        self._write_behind.flush()
        logger.info(
            "[mobile.pipeline.finalize_audit] done audit_id=%s status=completed rules_passed=%d rules_failed=%d coverage=%.2f",
            audit_id,
            counters.get("rules_passed", 0),
            counters.get("rules_failed", 0),
            summary.coverage,
        )
        return report

    def get_audit_status(self, audit_id: str) -> dict[str, Any]:
        counters = MobileEventBus.get_counters(audit_id)
        state = MobileEventBus.get_audit_state(audit_id)
        if state.get("status"):
            total = counters.get("rules_total", 0)
            pct = round(counters.get("rules_passed", 0) / total * 100, 1) if total else 0.0
            return {
                "audit_id": audit_id,
                "status": state.get("status"),
                "start_url": state.get("start_url"),
                "coverage": state.get("coverage"),
                "total_pages": counters.get("pages_discovered", 0),
                "pages_done": counters.get("pages_crawled", 0),
                "pages_failed": counters.get("pages_failed", 0),
                "rules_passed": counters.get("rules_passed", 0),
                "rules_failed": counters.get("rules_failed", 0),
                "pass_percentage": pct,
            }
        if counters["pages_discovered"] > 0 or counters["pages_crawled"] > 0:
            return {
                "audit_id": audit_id,
                "status": "running",
                "total_pages": counters.get("pages_discovered", 0),
                "pages_done": counters.get("pages_crawled", 0),
            }
        return {"audit_id": audit_id, "status": "unknown"}

    def get_report(self, audit_id: str) -> dict[str, Any] | None:
        state = MobileEventBus.get_audit_state(audit_id)
        if state.get("status") == "completed" and state.get("report"):
            return state["report"]
        return None

    # ── Persistence helpers ─────────────────────────────────────────

    async def _store_collected_data(self, audit_id: str, page_id: str, data: CollectedData) -> None:
        payload = {
            "url": data.url,
            "page_id": data.page_id,
            "audit_id": data.audit_id,
            "desktop": _fetch_to_dict(data.desktop),
            "mobile": _fetch_to_dict(data.mobile),
            "css_sheets": [
                {
                    "url": s.url,
                    "content_hash": s.content_hash,
                    "media": s.media,
                    "content": s.content,
                    "imported": s.imported,
                    "width_query_count": s.width_query_count,
                    "error": s.error,
                    "evaluated": s.evaluated,
                }
                for s in data.css_sheets
            ],
        }
        key = f"mobile:collected:{audit_id}:{page_id}"
        _redis = _get_sync_redis()
        if _redis is not None:
            try:
                _redis.setex(key, _COLLECTED_TTL_SECONDS, json.dumps(payload, default=str))
            except Exception as exc:
                logger.debug("Failed to store collected data for %s: %s", page_id, exc)

    async def _get_collected_data(self, audit_id: str, page_id: str) -> CollectedData | None:
        key = f"mobile:collected:{audit_id}:{page_id}"
        _redis = _get_sync_redis()
        if _redis is None:
            return None
        try:
            raw = _redis.get(key)
        except Exception:
            return None
        if not raw:
            return None
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return None
        from .models import CssSheet, RawFetch, RenderedPage

        desktop = RawFetch(**payload.get("desktop", {}))
        mobile = RawFetch(**payload.get("mobile", {}))
        sheets = [
            CssSheet(
                url=s.get("url", ""),
                content_hash=s.get("content_hash", ""),
                media=s.get("media", ""),
                content=s.get("content", ""),
                imported=s.get("imported", False),
                width_query_count=s.get("width_query_count", 0),
                error=s.get("error"),
                evaluated=s.get("evaluated", True),
            )
            for s in payload.get("css_sheets", [])
        ]
        return CollectedData(
            url=payload.get("url", ""),
            page_id=payload.get("page_id", page_id),
            audit_id=payload.get("audit_id", audit_id),
            desktop=desktop,
            mobile=mobile,
            css_sheets=sheets,
        )

    # ── Result upsert ───────────────────────────────────────────────

    async def _upsert_page_results(
        self,
        audit_id: str,
        page_id: str,
        url: str,
        results: list[Any],
        stage: str,
    ) -> None:
        serialized = []
        passed = failed = warned = not_eval = 0
        for r in results:
            d = r.to_dict() if hasattr(r, "to_dict") else {
                "rule_id": getattr(r, "rule_id", ""),
                "rule_name": getattr(r, "rule_name", ""),
                "status": getattr(r, "status", ""),
                "details": getattr(r, "details", {}) or {},
            }
            # Keep message + recommendation too.
            d["message"] = getattr(r, "message", "")
            d["recommendation"] = getattr(r, "recommendation", None)
            serialized.append(d)
            s = d.get("status", "")
            if s == "pass":
                passed += 1
            elif s == "fail":
                failed += 1
            elif s == "warn":
                warned += 1
            elif s == "not_evaluated":
                not_eval += 1

        page_result = {
            "url": url,
            "page_id": page_id,
            "audit_id": audit_id,
            "rule_results": serialized,
            "passed": passed,
            "failed": failed,
            "warned": warned,
            "not_evaluated": not_eval,
            "total_rules": len(serialized),
            "evaluated_count": passed + failed + warned,
            "total_count": len(serialized),
            "stage": stage,
            "status": "completed",
        }
        await self.page_store.upsert(audit_id, page_id, page_result)
        MobileEventBus.set_page_state(audit_id, url, page_result)

        for r in serialized:
            await self._emit("rule_checked", audit_id, {
                "url": url,
                "page_id": page_id,
                "rule_id": r.get("rule_id"),
                "rule_name": r.get("rule_name"),
                "status": r.get("status"),
                "passed": r.get("status") == "pass",
                "message": r.get("message"),
                "stage": stage,
            })

    async def _emit(self, event_type: str, audit_id: str, payload: dict[str, Any]) -> None:
        try:
            self.event_bus.emit(event_type, audit_id, data=payload)
        except Exception as exc:
            logger.debug("Mobile event emit failed (%s): %s", event_type, exc)

    @staticmethod
    def _empty_fetch(url: str, ua: str) -> Any:
        from ..models import RawFetch
        return RawFetch(url=url, ua=ua, evaluated=False, error="not fetched")


def _fetch_to_dict(fetch: Any) -> dict[str, Any]:
    return {
        "url": getattr(fetch, "url", ""),
        "ua": getattr(fetch, "ua", ""),
        "status_code": getattr(fetch, "status_code", 0),
        "final_url": getattr(fetch, "final_url", ""),
        "redirect_hops": getattr(fetch, "redirect_hops", []),
        "headers": getattr(fetch, "headers", {}),
        "vary": getattr(fetch, "vary", ""),
        "x_robots_tag": getattr(fetch, "x_robots_tag", ""),
        "html": getattr(fetch, "html", ""),
        "html_size": getattr(fetch, "html_size", 0),
        "error": getattr(fetch, "error", None),
        "evaluated": getattr(fetch, "evaluated", True),
    }


__all__ = ["MobileAuditService"]
