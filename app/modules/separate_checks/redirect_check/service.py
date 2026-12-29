"""Redirect check service — domain-level redirect chain analysis with streaming.

Orchestrates: sitemap/robots discovery → URL collection → per-URL redirect
check (via fetch_chain + browser fallback for meta-refresh) → enrichment
(via ResolveContext) → SSE event streaming → analysis/evaluation → persistence.
"""
from __future__ import annotations

import asyncio
import inspect
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx
from protego import Protego
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import async_session_factory
from app.core.logger import logger
from app.modules.crawler.models.crawl_pages import CrawlPage
from app.modules.crawler.models.page_seo_data import PageSEOData
from app.modules.crawler.services.site_discovery_service import (
    RobotsTxtEvidence,
    SiteDiscoveryResult,
    SiteDiscoveryService,
)
from app.modules.crawler.utils.url import validate_url_ssrf
from app.modules.separate_checks.bulk_status.schema import (
    RedirectCheckRequest as BulkRedirectCheckRequest,
)
from app.modules.separate_checks.bulk_status.service import RedirectCheckerService
from app.modules.separate_checks.link_analysis.crawler import SiteCrawler
from app.modules.separate_checks.redirect_check.playwright_audit import (
    audit_url_redirects_playwright,
)
from app.modules.separate_checks.redirect_check.redirect_report import (
    BlockedURL,
    analyze_result,
    build_report,
    fetch_chain,
    playwright_audit_to_analyzed,
    probe_soft_404,
    public_result,
)
from app.modules.streaming_audit.config import STREAMING_AUDIT_MAX_CONCURRENCY
from app.modules.streaming_audit.models.streaming_audit_run import StreamingAuditStatus
from app.modules.streaming_audit.services.streaming_audit_service import (
    StreamingAuditService,
    normalize_url,
)
from app.shared.utils.url_utils import normalize_host

from .constants import USER_AGENT
from .resolver import ResolveContext
from .schema import RedirectUrlResult
from .streaming_adapter import StreamingRedirectAdapter

# Chromium is expensive: never launch more than a couple at once, never wait forever.
BROWSER_FALLBACK_CONCURRENCY = 2
BROWSER_FALLBACK_TIMEOUT_SECONDS = 60


def _base_url(domain: str) -> str:
    """https://example.com/ from either 'example.com' or 'https://example.com'."""
    base = domain if domain.startswith(("http://", "https://")) else f"https://{domain}"
    return base.rstrip("/") + "/"


class ProgressTracker:
    """Concurrency-safe cumulative progress for one redirect check."""

    def __init__(self, total: int) -> None:
        self.total = total
        self.completed = 0
        self.succeeded = 0
        self.failed = 0
        self.skipped = 0
        self.current_url: str | None = None
        self.phase = "discovery"
        self.sequence = 0
        self.started_at = datetime.now(timezone.utc)
        self._lock = asyncio.Lock()

    async def finish(self, url: str, error: str | None) -> dict[str, Any]:
        async with self._lock:
            self.completed += 1
            if error:
                self.failed += 1
            else:
                self.succeeded += 1
            self.current_url = url
            self.sequence += 1
            return self.snapshot()

    async def skip(self, url: str) -> dict[str, Any]:
        async with self._lock:
            self.completed += 1
            self.skipped += 1
            self.current_url = url
            self.sequence += 1
            return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        percentage = round(100 * self.completed / self.total, 1) if self.total else 0.0
        elapsed = (datetime.now(timezone.utc) - self.started_at).total_seconds()
        rate = self.completed / elapsed if elapsed > 0 else 0.0
        eta_seconds = None
        if rate > 0 and self.completed < self.total:
            eta_seconds = round((self.total - self.completed) / rate, 1)
        return {
            "phase": self.phase,
            "processed": self.completed,
            "total": self.total,
            "percentage": percentage,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "skipped": self.skipped,
            "remaining": max(0, self.total - self.completed),
            "current_url": self.current_url,
            "sequence": self.sequence,
            "eta_seconds": eta_seconds,
            "elapsed_seconds": round(elapsed, 2),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }


class RedirectCheckService:
    """Domain-level redirect checker integrating with streaming_audit pipeline."""

    def __init__(self, redis: Any | None = None):
        self.redis = redis

    @staticmethod
    def _normalize_domain(raw_domain: str) -> tuple[str, str]:
        """Normalize input into (canonical_url, domain)."""
        cleaned = raw_domain.strip()
        if not cleaned:
            raise ValueError("domain must not be empty")
        if not cleaned.startswith(("http://", "https://")):
            cleaned = f"https://{cleaned}"
        parsed = urlparse(cleaned)
        host = normalize_host(parsed.netloc) or ""
        if not host:
            raise ValueError(f"Invalid domain provided: {raw_domain}")
        if "." not in host:
            raise ValueError(f"Domain must include a valid TLD: {raw_domain}")
        canonical_url = f"{parsed.scheme or 'https'}://{parsed.netloc}"
        return canonical_url, host

    @classmethod
    async def prepare_check(
        cls,
        domain: str,
        db: AsyncSession,
        max_urls: int = 500,
    ) -> str:
        """Validate input and create a StreamingAuditRun record. Returns audit_id."""
        canonical_url, normalized_domain = cls._normalize_domain(domain)
        service = StreamingAuditService(db)
        run = await service.create_run(
            seed_url=canonical_url,
            max_pages=max_urls,
            config={"redirect_check": True, "domain": normalized_domain},
        )
        await service.update_run(run.id, domain=normalized_domain)
        return str(run.id)

    async def discover_urls(
        self,
        domain: str,
        max_urls: int,
        max_depth: int | None = None,
    ) -> tuple[list[str], SiteDiscoveryResult, Protego | None, Any]:
        """Discover all checkable URLs for the domain.

        Combines sitemap URLs with crawled internal page URLs.
        Returns (deduplicated_url_list, site_discovery_result, robot_parser, crawl_result).
        """
        canonical_url, normalized_domain = self._normalize_domain(domain)

        logger.info("RedirectCheckService: starting URL discovery for %s", canonical_url)

        discovery = SiteDiscoveryService(
            canonical_url,
            timeout=int(settings.LINK_ANALYSIS_PAGE_TIMEOUT),
            max_child_sitemaps=40,
            max_urls_per_sitemap=5000,
            max_total_page_urls=settings.LINK_ANALYSIS_MAX_PAGES,
        )
        try:
            site_result: SiteDiscoveryResult = await asyncio.wait_for(
                discovery.discover(),
                timeout=settings.LINK_ANALYSIS_PAGE_TIMEOUT * 5,
            )
        except Exception as exc:
            logger.warning("RedirectCheckService: discovery failed for %s: %s", domain, exc)
            site_result = SiteDiscoveryResult(
                robots=RobotsTxtEvidence(url=f"{canonical_url}/robots.txt", exists=False),
            )

        sitemap_urls: set[str] = set()
        for sm in site_result.sitemaps:
            for u in sm.urls or []:
                try:
                    norm = normalize_url(u)
                    if norm:
                        sitemap_urls.add(norm)
                except Exception:
                    pass
            for child in sm.child_sitemaps or []:
                try:
                    norm = normalize_url(child)
                    if norm:
                        sitemap_urls.add(norm)
                except Exception:
                    pass

        logger.info(
            "RedirectCheckService: discovery complete — sitemaps=%d, robots_exists=%s, sitemap_urls=%d",
            len(site_result.sitemaps),
            site_result.robots.exists,
            len(sitemap_urls),
        )

        crawler = SiteCrawler(
            canonical_url=canonical_url,
            domain=normalized_domain,
            max_pages=max_urls,
            max_depth=max_depth,
        )
        crawl_result: Any = None
        try:
            crawl_result = await crawler.crawl()
        except Exception as exc:
            logger.warning("RedirectCheckService: crawl failed for %s: %s", domain, exc)
        finally:
            if crawler._page_crawler is not None:
                try:
                    await crawler._page_crawler.http_fetcher.close()
                except Exception:
                    pass
                crawler._page_crawler = None

        all_urls: list[str] = list(sitemap_urls)

        if crawl_result:
            for page_url in crawl_result.graph.pages:
                if page_url not in sitemap_urls:
                    all_urls.append(page_url)
            for url in crawl_result.sitemap_urls:
                try:
                    norm_url = normalize_url(url)
                    if norm_url and norm_url not in sitemap_urls:
                        all_urls.append(norm_url)
                except Exception:
                    pass

        all_urls = all_urls[:max_urls]

        logger.info(
            "RedirectCheckService: discovered %d total URLs (sitemap=%d, crawl=%d)",
            len(all_urls), len(sitemap_urls), len(all_urls) - len(sitemap_urls),
        )
        print(f"[redirect-check] Discovered {len(all_urls)} URLs for {domain}", flush=True)

        robot_parser: Protego | None = None
        if site_result.robots.exists and site_result.robots.content:
            try:
                robot_parser = Protego.parse(site_result.robots.content)
            except Exception as exc:
                logger.warning("RedirectCheckService: failed to parse robots.txt: %s", exc)

        return all_urls, site_result, robot_parser, crawl_result

    async def _build_seo_map(
        self,
        db: AsyncSession,
        audit_id: str,
    ) -> dict[str, dict[str, Any]]:
        """Query PageSEOData + CrawlPage for the given audit_id, keyed by normalized URL."""
        audit_uuid = uuid.UUID(str(audit_id))
        page_rows = (
            await db.execute(
                select(CrawlPage).where(CrawlPage.audit_id == audit_uuid)
            )
        ).scalars().all()

        if not page_rows:
            return {}

        page_ids = [p.id for p in page_rows]
        seo_rows = (
            await db.execute(
                select(PageSEOData).where(PageSEOData.page_id.in_(page_ids))
            )
        ).scalars().all()
        seo_by_page = {row.page_id: row for row in seo_rows}

        url_to_seo: dict[str, dict[str, Any]] = {}
        for page in page_rows:
            try:
                norm = normalize_url(page.final_url or page.url)
                if not norm:
                    continue
                seo = seo_by_page.get(page.id)
                if seo:
                    url_to_seo[norm] = {
                        "title": seo.title,
                        "meta_description": seo.meta_description,
                        "canonical": seo.canonical,
                        "robots_meta": seo.robots_meta,
                        "page_metadata": seo.page_metadata or {},
                    }
            except Exception:
                pass

        return url_to_seo

    @staticmethod
    def _build_source_map(crawl_result: Any) -> dict[str, list[str]]:
        """Build a map of target_url -> source_pages from the link graph."""
        if crawl_result is None:
            return {}

        source_map: dict[str, list[str]] = {}
        graph = crawl_result.graph

        for source_url, targets in graph.edges_by_source.items():
            for target_url in targets:
                try:
                    norm_target = normalize_url(target_url)
                    if norm_target:
                        source_map.setdefault(norm_target, [])
                        if source_url not in source_map[norm_target]:
                            source_map[norm_target].append(source_url)
                except Exception:
                    pass

        return source_map

    @staticmethod
    def _build_sitemap_url_set(site_result: SiteDiscoveryResult) -> set[str]:
        """Extract all normalized URLs from discovered sitemaps."""
        url_set: set[str] = set()
        for sm in site_result.sitemaps:
            for u in sm.urls or []:
                try:
                    norm = normalize_url(u)
                    if norm:
                        url_set.add(norm)
                except Exception:
                    pass
        return url_set

    def _build_context(
        self,
        domain: str,
        site_result: SiteDiscoveryResult,
        robot_parser: Protego | None,
        seo_map: dict[str, dict[str, Any]],
        source_map: dict[str, list[str]],
    ) -> ResolveContext:
        """Build the ResolveContext shared across all URL resolutions."""
        return ResolveContext(
            site_discovery=site_result,
            sitemap_url_set=self._build_sitemap_url_set(site_result),
            url_to_seo=seo_map,
            url_to_sources=source_map,
            robot_parser=robot_parser,
            domain=domain,
        )

    async def run_check_async(
        self,
        audit_id: str,
        domain: str,
        db: AsyncSession | None = None,
        update_state: Callable[[str, dict | None], None] | None = None,
max_urls: int = 500,
        max_hops: int | None = None,
        max_depth: int | None = None,
    ) -> dict[str, Any]:
        """Execute the full domain redirect check workflow.

        Phases: discovery → check → enrich → stream → evaluate → persist.
        """
        start_time = time.perf_counter()

        if update_state:
            update_state("PROGRESS", {"phase": "discovery", "message": f"Discovering URLs for {domain}..."})

        urls, site_result, robot_parser, crawl_result = await self.discover_urls(
            domain, max_urls, max_depth=max_depth
        )

        if db is not None:
            return await self._execute(
                audit_id, domain, db, urls, site_result, robot_parser,
                crawl_result, update_state, start_time, max_hops,
            )

        async with async_session_factory() as session:
            try:
                result = await self._execute(
                    audit_id, domain, session, urls, site_result, robot_parser,
                    crawl_result, update_state, start_time, max_hops,
                )
                await session.commit()
                return result
            except Exception:
                await session.rollback()
                raise

    @staticmethod
    def _analyzed_to_result(url: str, analyzed: dict, context: ResolveContext) -> RedirectUrlResult:
        """Slim API result (``public_result``) + SEO context from ``ResolveContext``."""
        seo_data = context.get_seo_data(url) if context else None
        # Prefer live-DOM canonical from the Playwright audit; fall back to stored SEO data.
        canonical = analyzed.get("canonical") or (seo_data.get("canonical") if seo_data else None)
        return RedirectUrlResult.model_validate({
            **public_result(analyzed),
            "canonical": canonical,
            "robots_allowed": context.robots_allows(url) if context else True,
            "in_sitemap": context.is_in_sitemap(url) if context else False,
            "source_pages": context.get_source_pages(url) if context else [],
            "is_noindex": analyzed.get("is_noindex", False),
            "canonical_conflict": analyzed.get("canonical_conflict", False),
            "has_client_side_redirect": analyzed.get("has_client_side_redirect", False),
            "has_temporary_redirect": analyzed.get("has_temporary_redirect", False),
            "hop_count": analyzed.get("hop_count", 0),
            "is_chain": analyzed.get("is_chain", False),
            "issues": analyzed.get("issues", []),
        })

    @staticmethod
    def _browser_result_to_raw(url: str, result: Any) -> dict:
        """Convert a bulk_status ``RedirectResult`` (Chromium navigation chain) to a raw dict
        for :func:`analyze_result`.

        Hops are plain navigations; ``analyze_result`` marks a hop as a client-side redirect
        when the next hop is on a different URL. If the browser reports a final URL that never
        appears as a hop (JS redirect not recorded as a hop), it is appended as the last hop.
        """
        dump = result.model_dump(by_alias=True, exclude_none=True)
        hops = [{
            "url": h.get("url", ""),
            "status": h.get("status"),
            "location": h.get("resolved") or h.get("location"),
            "latency_ms": h.get("latencyMs", 0),
        } for h in dump.get("hops", [])]

        final_url = dump.get("finalUrl")
        if hops and final_url and final_url not in {h["url"] for h in hops}:
            hops.append({"url": final_url, "status": dump.get("finalStatus"),
                         "location": None, "latency_ms": 0})
        return {
            "url": url,
            "hops": hops,
            "error": result.error,
            "error_type": "browser_error" if result.error else None,
            "browser_checked": True,
        }

    async def _execute(
        self,
        audit_id: str,
        domain: str,
        db: AsyncSession,
        urls: list[str],
        site_result: SiteDiscoveryResult,
        robot_parser: Protego | None,
        crawl_result: Any,
        update_state: Callable[[str, dict | None], None] | None,
        start_time: float,
        max_hops: int | None = None,
    ) -> dict[str, Any]:
        """Execute the check on an active DB session.

        Uses ``fetch_chain`` with a shared ``httpx.AsyncClient`` as the
        primary HTTP fetcher.  When ``fetch_chain`` detects a client-side
        meta-refresh/JS redirect, ``RedirectCheckerService.check`` provides a
        browser fallback.  Post-loop analysis uses ``build_report`` (which
        internally calls ``analyze_result`` + ``build_findings``) plus a
        ``probe_soft_404`` check.
        """
        svc = StreamingAuditService(db)
        adapter = StreamingRedirectAdapter()
        browser_checker = RedirectCheckerService()
        progress_stop = asyncio.Event()
        progress_task: asyncio.Task | None = None
        persist_task: asyncio.Task | None = None

        # Idempotency: if the run already completed (e.g. Celery retry of an
        # already-finished job), return the stored result instead of re-checking.
        try:
            existing = await svc.get_run(audit_id)
        except Exception:
            existing = None
        if (existing is not None
                and getattr(existing, "status", None) is StreamingAuditStatus.COMPLETED
                and isinstance(existing.final_summary, dict)
                and existing.final_summary.get("redirect_results")):
            logger.info("RedirectCheckService: audit %s already completed; skipping re-check", audit_id)
            return {
                "status": "completed",
                "audit_id": audit_id,
                "domain": domain,
                "total_checked": len(existing.final_summary.get("redirect_results", [])),
                "total_findings": len(existing.final_summary.get("findings", [])),
                "cost_seconds": existing.final_summary.get("cost_seconds", 0),
            }

        await svc.update_run(
            audit_id,
            status=StreamingAuditStatus.PROCESSING,
        )
        await adapter.clear_event_store(audit_id)

        logger.info("RedirectCheckService: starting URL checks for audit_id=%s, urls=%d", audit_id, len(urls))

        if update_state:
            update_state("PROGRESS", {
                "phase": "discovered",
                "message": f"Discovered {len(urls)} URLs for {domain}",
                "total_urls": len(urls),
                "processed": 0,
            })

        await adapter.publish_event(
            audit_id,
            "discovery_complete",
            {
                "total_urls": len(urls),
                "domain": domain,
                "sitemaps_found": len(site_result.sitemaps),
                "robots_exists": site_result.robots.exists,
            },
        )

        seo_map = await self._build_seo_map(db, audit_id)
        source_map = self._build_source_map(crawl_result)
        context = self._build_context(domain, site_result, robot_parser, seo_map, source_map)

        if max_hops is None:
            max_hops = settings.LINK_ANALYSIS_MAX_REDIRECT_HOPS
        browser_sem = asyncio.Semaphore(BROWSER_FALLBACK_CONCURRENCY)
        timeout = httpx.Timeout(settings.LINK_CHECK_TIMEOUT)
        limits = httpx.Limits(
            max_connections=STREAMING_AUDIT_MAX_CONCURRENCY,
            max_keepalive_connections=STREAMING_AUDIT_MAX_CONCURRENCY,
        )
        client = httpx.AsyncClient(
            follow_redirects=False,
            timeout=timeout,
            headers={"User-Agent": USER_AGENT},
            limits=limits,
        )

        results: list[RedirectUrlResult] = []
        raw_results: list[dict] = []
        tracker = ProgressTracker(len(urls))
        semaphore = asyncio.Semaphore(STREAMING_AUDIT_MAX_CONCURRENCY)

        async def _persist_progress_loop() -> None:
            last_snapshot: dict[str, Any] | None = None
            while not progress_stop.is_set():
                snapshot = tracker.snapshot()
                if snapshot != last_snapshot:
                    last_snapshot = snapshot
                    try:
                        await adapter.publish_event(audit_id, "progress", snapshot)
                    except Exception as exc:
                        logger.warning("RedirectCheckService: progress publish failed: %s", exc)
                    try:
                        async with async_session_factory() as session:
                            progress_svc = StreamingAuditService(session)
                            run = await progress_svc.get_run(audit_id)
                            if run is not None:
                                final_summary = dict(run.final_summary or {})
                                final_summary["progress"] = snapshot
                                await progress_svc.update_run(
                                    audit_id,
                                    final_summary=final_summary,
                                    discovered_count=len(urls),
                                    completed_count=snapshot["succeeded"],
                                    failed_count=snapshot["failed"],
                                    processing_count=max(0, len(urls) - snapshot["completed"]),
                                )
                    except Exception as exc:
                        logger.warning("RedirectCheckService: progress persistence failed: %s", exc)
                if progress_stop.is_set():
                    break
                try:
                    await asyncio.wait_for(progress_stop.wait(), timeout=2)
                except asyncio.TimeoutError:
                    pass

        progress_task = asyncio.create_task(_persist_progress_loop())

        persist_queue: asyncio.Queue[RedirectUrlResult | None] = asyncio.Queue()
        persisted_urls: set[str] = set()
        attempted_urls: set[str] = set()
        persistence_failed_count = 0
        failed_urls: list[str] = []

        async def _persist_one(resolved: RedirectUrlResult) -> bool:
            nonlocal persistence_failed_count
            attempted_urls.add(resolved.url)
            try:
                await svc.upsert_page_result(
                    audit_id=audit_id,
                    normalized_url=resolved.url,
                    canonical_url=resolved.canonical,
                    processing_status="completed" if not resolved.error else "failed",
                    http_status=resolved.final_status,
                    page_score=None,
                    processing_latency_ms=0,
                    parsed_payload=None,
                    page_findings={
                        "state": resolved.state,
                        "redirect_count": resolved.redirect_count,
                        "redirect_type": resolved.redirect_type,
                        "final_url": resolved.final_url,
                        "final_status": resolved.final_status,
                        "error": resolved.error,
                    },
                    discovered_urls=[],
                    error_info=resolved.error,
                )
                persisted_urls.add(resolved.url)
                return True
            except Exception as exc:
                persistence_failed_count += 1
                if len(failed_urls) < 20:
                    failed_urls.append(resolved.url)
                logger.error(
                    "RedirectCheckService: persistence failed for %s: %s",
                    resolved.url, exc,
                )
                return False

        async def _persist_worker() -> None:
            while True:
                resolved = await persist_queue.get()
                try:
                    if resolved is None:
                        return
                    await _persist_one(resolved)
                finally:
                    persist_queue.task_done()

        persist_task = asyncio.create_task(_persist_worker())

        async def _check_single(url: str) -> RedirectUrlResult | None:
            acquired = False
            async with semaphore:
                acquired = await adapter.reserve_slot(audit_id, limit=STREAMING_AUDIT_MAX_CONCURRENCY)
                try:
                    async def _validate_hop(hop_url: str) -> None:
                        # runs before EVERY request, including redirect targets
                        try:
                            await asyncio.to_thread(validate_url_ssrf, hop_url, False)
                        except Exception as exc:
                            raise BlockedURL(str(exc)) from exc

                    # --- Playwright-first redirect audit (default) ---
                    analyzed = None
                    raw_for_results: dict | None = None
                    try:
                        audit = await audit_url_redirects_playwright(
                            url,
                            max_hops=max_hops or settings.LINK_ANALYSIS_MAX_REDIRECT_HOPS,
                            js_wait_ms=2500,
                            user_agent=USER_AGENT,
                        )
                        browser_unusable = (
                            any(
                                i.get("code") in ("BROWSER_UNAVAILABLE", "NAVIGATION_ERROR")
                                for i in audit.issues
                            )
                            and not audit.hops
                        )
                        if browser_unusable:
                            logger.warning(
                                "RedirectCheckService: playwright browser unavailable for %s, "
                                "falling back to httpx",
                                url,
                            )
                            analyzed = None
                        else:
                            analyzed = playwright_audit_to_analyzed(audit)
                            raw_for_results = analyzed
                    except Exception as exc:
                        logger.warning(
                            "RedirectCheckService: playwright audit failed for %s: %s", url, exc
                        )

                    if analyzed is None:
                        # Fallback: httpx fetch_chain (+ Chromium fallback for client signals)
                        raw = await fetch_chain(client, url, max_hops=max_hops, validator=_validate_hop)

                        signal_hop = next(
                            (h for h in raw.get("hops", []) if h.get("client_signal")), None
                        )
                        if signal_hop and not raw.get("error"):
                            raw["client_signal"] = signal_hop["client_signal"]
                            raw["client_target"] = signal_hop.get("client_target")
                            logger.info(
                                "RedirectCheckService: browser fallback (%s): %s",
                                signal_hop["client_signal"],
                                url,
                            )
                            try:
                                req = BulkRedirectCheckRequest(mode="urls", urls=[url], max_urls=1)
                                async with browser_sem:
                                    response = await asyncio.wait_for(
                                        browser_checker.check(req),
                                        timeout=BROWSER_FALLBACK_TIMEOUT_SECONDS,
                                    )
                                if response.data.results:
                                    browser_raw = self._browser_result_to_raw(
                                        url, response.data.results[0]
                                    )
                                    if browser_raw["error"]:
                                        logger.warning(
                                            "RedirectCheckService: browser error for %s: %s",
                                            url,
                                            browser_raw["error"],
                                        )
                                    else:
                                        browser_raw["client_signal"] = raw["client_signal"]
                                        browser_raw["client_target"] = raw["client_target"]
                                        raw = browser_raw
                            except Exception as exc:
                                logger.warning(
                                    "RedirectCheckService: browser fallback failed for %s: %s",
                                    url,
                                    exc,
                                )

                        raw["source_pages"] = context.get_source_pages(url)
                        analyzed = analyze_result(raw)
                        raw_for_results = raw

                    analyzed["source_pages"] = context.get_source_pages(url)

                    resolved = self._analyzed_to_result(url, analyzed, context)
                    progress = await tracker.finish(resolved.url, resolved.error)

                    await adapter.publish_event(
                        audit_id,
                        "url_checked",
                        {
                            "url": resolved.url,
                            "state": resolved.state,
                            "redirect_count": resolved.redirect_count,
                            "redirect_type": resolved.redirect_type,
                            "final_url": resolved.final_url,
                            "final_status": resolved.final_status,
                            "error": resolved.error,
                            "hops": [h.model_dump(exclude_none=True) for h in resolved.hops],
                            "processed": progress["processed"],
                            "total": progress["total"],
                            "percentage": progress["percentage"],
                            "succeeded": progress["succeeded"],
                            "failed": progress["failed"],
                            "skipped": progress["skipped"],
                        },
                    )

                    if update_state:
                        update_state("PROGRESS", {
                            "phase": "checking",
                            "message": f"Checked {progress['processed']}/{progress['total']} URLs",
                            "processed": progress["processed"],
                            "total": progress["total"],
                            "percentage": progress["percentage"],
                            "succeeded": progress["succeeded"],
                            "failed": progress["failed"],
                            "skipped": progress["skipped"],
                        })

                    results.append(resolved)
                    raw_results.append(raw_for_results)
                    await persist_queue.put(resolved)
                    return resolved

                except Exception as exc:
                    logger.warning("RedirectCheckService: error checking %s: %s", url, exc)
                    failed_raw = {"url": url, "hops": [], "error": str(exc) or type(exc).__name__,
                                  "error_type": "check_failed",
                                  "source_pages": context.get_source_pages(url)}
                    failed_result = self._analyzed_to_result(url, analyze_result(failed_raw), context)
                    results.append(failed_result)
                    raw_results.append(failed_raw)
                    await persist_queue.put(failed_result)
                    progress = await tracker.finish(url, str(exc) or type(exc).__name__)
                    if update_state:
                        update_state("PROGRESS", {
                            "phase": "checking",
                            "message": f"Error checking {url}: {exc}",
                            "processed": progress["processed"],
                            "total": progress["total"],
                            "percentage": progress["percentage"],
                            "succeeded": progress["succeeded"],
                            "failed": progress["failed"],
                            "skipped": progress["skipped"],
                        })
                    return None
                finally:
                    if acquired:
                        await adapter.release_slot(audit_id)

        try:
            tasks = [asyncio.create_task(_check_single(url)) for url in urls]
            completed = await asyncio.gather(*tasks, return_exceptions=True)

            for item in completed:
                if isinstance(item, Exception):
                    logger.warning("RedirectCheckService: task error: %s", item)

            seen_urls = {r.url for r in results}
            for url in urls:
                if url not in seen_urls:
                    logger.warning("RedirectCheckService: no result for %s; recording it as not checked", url)
                    await tracker.finish(url, "not_checked")
                    failed_raw = {"url": url, "hops": [], "error": "not checked",
                                  "error_type": "not_checked"}
                    results.append(self._analyzed_to_result(url, analyze_result(failed_raw), context))
                    raw_results.append(failed_raw)

            async def _stop_progress() -> None:
                progress_stop.set()
                if progress_task is not None and not progress_task.done():
                    try:
                        await asyncio.wait_for(progress_task, timeout=5)
                    except asyncio.TimeoutError:
                        progress_task.cancel()
                        try:
                            await progress_task
                        except asyncio.CancelledError:
                            pass
                    except asyncio.CancelledError:
                        pass

            await _stop_progress()

            # Persist results incrementally through a single-worker queue so concurrent
            # URL checks never share the DB session. Drain the queue before finalizing.
            await persist_queue.put(None)
            if persist_task is not None:
                await persist_task
            for resolved in results:
                if resolved.url not in persisted_urls and resolved.url not in attempted_urls:
                    await _persist_one(resolved)

            extra_findings: list[dict] = []
            try:
                extra_findings = await probe_soft_404(client, _base_url(domain))
            except Exception as exc:
                logger.warning("RedirectCheckService: soft-404 probe failed: %s", exc)

            report = build_report(domain, raw_results, extra_findings)
            cost_seconds = round(time.perf_counter() - start_time, 3)

            logger.info(
                "RedirectCheckService: analysis complete audit_id=%s total=%d findings=%d status=%s",
                audit_id, len(results), len(report["findings"]), report["overall_status"],
            )

            tracker.phase = "completed"
            final_progress = tracker.snapshot()
            await adapter.publish_event(audit_id, "progress", final_progress)

            await svc.update_run(
                audit_id,
                status=StreamingAuditStatus.PARTIAL if persistence_failed_count > 0
                else StreamingAuditStatus.COMPLETED,
                completed_count=tracker.succeeded,
                failed_count=tracker.failed,
                final_summary={
                    "total_checked": len(results),
                    "redirect_results": [
                        r.model_dump(exclude_none=True) for r in results
                    ],
                    "summary": report["summary"],
                    "findings": report["findings"],
                    "recommendations": report["recommendations"],
                    "overall_status": report["overall_status"],
                    "severity": report["severity"],
                    "cost_seconds": cost_seconds,
                    "progress": final_progress,
                    "not_checked_count": tracker.skipped,
                    "persistence_failed_count": persistence_failed_count,
                    "persistence_failed_urls": failed_urls,
                },
            )

            await adapter.publish_event(
                audit_id,
                "completed",
                {
                    "total_checked": len(results),
                    "summary": report["summary"],
                    "findings": report["findings"],
                    "recommendations": report["recommendations"],
                    "overall_status": report["overall_status"],
                    "severity": report["severity"],
                    "cost_seconds": cost_seconds,
                    "findings_count": len(report["findings"]),
                    "progress": final_progress,
                },
            )

            return {
                "status": "completed",
                "audit_id": audit_id,
                "domain": domain,
                "total_checked": len(results),
                "total_findings": len(report["findings"]),
                "cost_seconds": cost_seconds,
            }
        finally:
            if persist_task is not None and not persist_task.done():
                persist_task.cancel()
                try:
                    await persist_task
                except asyncio.CancelledError:
                    pass
            progress_stop.set()
            if progress_task is not None:
                progress_task.cancel()
                try:
                    await progress_task
                except asyncio.CancelledError:
                    pass
            await client.aclose()
            try:
                await adapter.close()
            except Exception:
                pass
            for closer in ("aclose", "close"):          # release Chromium if the checker holds it
                fn = getattr(browser_checker, closer, None)
                if callable(fn):
                    try:
                        res = fn()
                        if inspect.isawaitable(res):
                            await res
                    except Exception as exc:
                        logger.warning("RedirectCheckService: browser checker close failed: %s", exc)
                    break
