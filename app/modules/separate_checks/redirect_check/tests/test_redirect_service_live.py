"""Live local-server integration tests for the redirect checker service.

The service normally blocks private/localhost hosts via SSRF protection. These
tests exercise real HTTP redirect behaviour (301/302/307/308, chains, loops,
too many redirects, 404) by patching that guard and pointing at a local server.
"""
from __future__ import annotations

import asyncio
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from contextlib import asynccontextmanager

from app.modules.separate_checks.redirect_check import service as redirect_service
from app.modules.separate_checks.redirect_check.service import RedirectCheckService
from app.modules.streaming_audit.models.streaming_audit_run import StreamingAuditStatus
from app.modules.streaming_audit.services.streaming_audit_service import StreamingAuditService


@asynccontextmanager
async def _no_browser_page(config):
    # Force the httpx fallback path: this test asserts httpx-specific behaviour
    # (e.g. "suspected" client redirect) and must not depend on a live browser.
    yield None


def _patch_service(service):
    mock_browser = MagicMock()
    mock_browser.check = AsyncMock(
        return_value=MagicMock(data=MagicMock(results=[]))
    )
    mock_browser.aclose = AsyncMock()

    mock_adapter = MagicMock()
    for method_name in ("clear_event_store", "reserve_slot", "release_slot", "publish_event", "close"):
        setattr(mock_adapter, method_name, AsyncMock())
    mock_adapter.reserve_slot.return_value = True

    browser_pool_patch = patch(
        "app.modules.separate_checks.redirect_check.playwright_audit.BrowserPool.get_instance",
        return_value=MagicMock(get_page=lambda config: _no_browser_page(config)),
    )
    browser_patch = patch(
        "app.modules.separate_checks.redirect_check.service.RedirectCheckerService",
        return_value=mock_browser,
    )
    adapter_patch = patch(
        "app.modules.separate_checks.redirect_check.service.StreamingRedirectAdapter",
        return_value=mock_adapter,
    )
    patches = [
        patch.object(service, "_build_seo_map", new_callable=AsyncMock, return_value={}),
        patch(
            "app.modules.separate_checks.redirect_check.service.audit_url_redirects_playwright",
            new_callable=AsyncMock,
            side_effect=RuntimeError("playwright unavailable in test"),
        ),
        patch(
            "app.modules.separate_checks.redirect_check.service.validate_url_ssrf",
            return_value=None,
        ),
        patch(
            "app.modules.separate_checks.redirect_check.service.probe_soft_404",
            new_callable=AsyncMock,
            return_value=[],
        ),
        browser_pool_patch,
        browser_patch,
        adapter_patch,
    ]
    for p in patches:
        p.start()
    return patches, mock_adapter


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/ok":
            self._respond(200, b"ok")
        elif path == "/r301":
            self._redirect(301, "/ok")
        elif path == "/r302":
            self._redirect(302, "/ok")
        elif path == "/r307":
            self._redirect(307, "/ok")
        elif path == "/r308":
            self._redirect(308, "/ok")
        elif path == "/chain1":
            self._redirect(301, "/chain2")
        elif path == "/chain2":
            self._redirect(302, "/ok")
        elif path == "/loop-a":
            self._redirect(302, "/loop-b")
        elif path == "/loop-b":
            self._redirect(302, "/loop-a")
        elif path == "/missing":
            self._respond(404, b"missing")
        elif path.startswith("/many/"):
            try:
                index = int(path.rsplit("/", 1)[1])
            except ValueError:
                self._respond(404, b"bad")
                return
            if index < 11:
                self._redirect(301, f"/many/{index + 1}")
            else:
                self._respond(200, b"finally ok")
        elif path == "/soft":
            body = b'<meta http-equiv="refresh" content="0;url=/ok">'
            self._respond(200, body, content_type="text/html")
        else:
            self._respond(404, b"unknown")

    def _redirect(self, status: int, location: str) -> None:
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _respond(self, status: int, body: bytes, content_type: str = "text/plain") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def local_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _patch_service(service):
    mock_browser = MagicMock()
    mock_browser.check = AsyncMock(
        return_value=MagicMock(data=MagicMock(results=[]))
    )
    mock_browser.aclose = AsyncMock()

    mock_adapter = MagicMock()
    for method_name in ("clear_event_store", "reserve_slot", "release_slot", "publish_event", "close"):
        setattr(mock_adapter, method_name, AsyncMock())
    mock_adapter.reserve_slot.return_value = True

    browser_patch = patch(
        "app.modules.separate_checks.redirect_check.service.RedirectCheckerService",
        return_value=mock_browser,
    )
    adapter_patch = patch(
        "app.modules.separate_checks.redirect_check.service.StreamingRedirectAdapter",
        return_value=mock_adapter,
    )
    patches = [
        patch.object(service, "_build_seo_map", new_callable=AsyncMock, return_value={}),
        patch(
            "app.modules.separate_checks.redirect_check.service.audit_url_redirects_playwright",
            new_callable=AsyncMock,
            side_effect=RuntimeError("playwright unavailable in test"),
        ),
        patch(
            "app.modules.separate_checks.redirect_check.service.validate_url_ssrf",
            return_value=None,
        ),
        patch(
            "app.modules.separate_checks.redirect_check.service.probe_soft_404",
            new_callable=AsyncMock,
            return_value=[],
        ),
        browser_patch,
        adapter_patch,
    ]
    for p in patches:
        p.start()
    return patches, mock_adapter


class _TrackingSession:
    def __init__(self) -> None:
        self.concurrent_errors: list[RuntimeError] = []
        self._active = 0

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        self._active += 1
        if self._active > 1:
            self._active -= 1
            err = RuntimeError("Concurrent DB operation")
            self.concurrent_errors.append(err)
            raise err
        try:
            await asyncio.sleep(0.001)
            result = MagicMock()
            result.scalar_one.return_value = MagicMock()
            result.scalar_one_or_none.return_value = MagicMock()
            return result
        finally:
            self._active -= 1

    async def commit(self) -> None:
        pass

    async def rollback(self) -> None:
        pass

    async def refresh(self, *args: Any, **kwargs: Any) -> None:
        pass

    def add(self, *args: Any, **kwargs: Any) -> None:
        pass

    def begin(self) -> Any:
        return MagicMock()

    async def close(self) -> None:
        pass


@pytest.mark.asyncio
async def test_live_redirect_statuses_chains_loops_and_too_many(local_server):
    service = RedirectCheckService()
    urls = [
        f"{local_server}/ok",
        f"{local_server}/r301",
        f"{local_server}/r302",
        f"{local_server}/r307",
        f"{local_server}/r308",
        f"{local_server}/chain1",
        f"{local_server}/loop-a",
        f"{local_server}/missing",
        f"{local_server}/many/0",
        f"{local_server}/soft",
    ]
    session = _TrackingSession()
    update_run_calls: list[dict] = []
    original_update_run = StreamingAuditService.update_run

    async def spy_update_run(self_svc, audit_id_arg, **values):
        update_run_calls.append(values)
        return await original_update_run(self_svc, audit_id_arg, **values)

    patches, mock_adapter = _patch_service(service)
    assert redirect_service.StreamingRedirectAdapter.return_value is mock_adapter
    assert type(redirect_service.StreamingRedirectAdapter.return_value.clear_event_store).__name__ == "AsyncMock"
    try:
        with patch.object(StreamingAuditService, "update_run", spy_update_run):
            result = await service._execute(
                audit_id=str(uuid.uuid4()),
                domain="127.0.0.1",
                db=session,
                urls=urls,
                site_result=MagicMock(),
                robot_parser=None,
                crawl_result=None,
                update_state=None,
                start_time=0.0,
                max_hops=10,
            )
    finally:
        for p in patches:
            p.stop()

    assert result["total_checked"] == 10
    assert not session.concurrent_errors

    progress_events = [
        call.args[2]
        for call in mock_adapter.publish_event.await_args_list
        if call.args[1] == "progress"
    ]
    assert progress_events, "expected at least one progress event"
    assert progress_events[-1]["percentage"] == 100.0
    assert progress_events[-1]["phase"] == "completed"
    assert progress_events[-1]["processed"] == 10

    final = update_run_calls[-1]
    assert final["status"] == StreamingAuditStatus.COMPLETED
    assert final["completed_count"] == 10
    assert final["failed_count"] == 0
    completed_events = [
        call.args[2]
        for call in mock_adapter.publish_event.await_args_list
        if call.args[1] == "completed"
    ]
    assert completed_events
    completed = completed_events[-1]
    assert completed["findings_count"] == len(completed["findings"])
    assert completed["recommendations"]
    assert completed["progress"]["percentage"] == 100.0
    assert final["final_summary"]["findings"] == completed["findings"]
    assert final["final_summary"]["progress"] == completed["progress"]
    summary = final["final_summary"]["summary"]
    by_url = {r["url"]: r for r in final["final_summary"]["redirect_results"]}

    assert by_url[f"{local_server}/r301"]["state"] == "redirected"
    assert by_url[f"{local_server}/r301"]["redirect_count"] == 1
    assert by_url[f"{local_server}/r302"]["redirect_count"] == 1
    assert by_url[f"{local_server}/r307"]["redirect_count"] == 1
    assert by_url[f"{local_server}/r308"]["redirect_count"] == 1
    assert by_url[f"{local_server}/chain1"]["redirect_count"] == 2
    assert by_url[f"{local_server}/chain1"]["final_status"] == 200
    assert by_url[f"{local_server}/loop-a"]["state"] == "loop"
    loop_record = summary["loop_records"][0]
    assert loop_record["url"] == f"{local_server}/loop-a"
    assert loop_record["loop_target"] == f"{local_server}/loop-a"
    assert loop_record["cycle"] == [
        f"{local_server}/loop-a",
        f"{local_server}/loop-b",
        f"{local_server}/loop-a",
    ]
    assert by_url[f"{local_server}/missing"]["state"] == "broken"
    assert by_url[f"{local_server}/missing"]["final_status"] == 404
    assert by_url[f"{local_server}/many/0"]["state"] == "too_many_redirects"
    assert by_url[f"{local_server}/soft"]["client_redirect"] == "suspected"

    assert summary["too_many_redirects"] == 1
    assert len(summary["loop_records"]) == 1
    assert len(summary["chains"]) == 2
    assert {c["url"] for c in summary["chains"]} == {
        f"{local_server}/chain1",
        f"{local_server}/many/0",
    }
    assert summary["broken_destinations"] >= 1
    statuses = [h["status"] for h in by_url[f"{local_server}/r301"]["hops"]]
    assert statuses == [301, 200]