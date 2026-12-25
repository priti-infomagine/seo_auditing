from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import settings
from app.modules.category_check.geo.schema import GeoAuditConfig
from app.modules.category_check.geo.service import (
    GeoAuditError,
    GeoAuditService,
    _decode_ollama_json,
    _extract_page_features,
    _score_page,
    generate_visibility_queries,
)

HTML = """
<!doctype html>
<html>
  <head>
    <title>Solar panels for small businesses | BrightCo</title>
    <meta name="author" content="BrightCo Energy Team">
    <meta property="article:published_time" content="2026-01-01">
    <script type="application/ld+json">
      {"@context":"https://schema.org","@type":"Organization","name":"BrightCo",
       "sameAs":["https://www.linkedin.com/company/brightco"]}
    </script>
  </head>
  <body>
    <h1>Solar panels for small businesses</h1>
    <h2>What are solar panels?</h2>
    <p>Solar panels convert sunlight into electricity for buildings. This specific
    explanation includes measurable facts such as 20 percent savings and helps
    small businesses understand how solar energy works. Solar panels can reduce
    operating costs when systems are properly sized and maintained. The actual
    results depend on location, usage, installation quality, and available
    incentives, so businesses should review local data before making decisions.</p>
    <p>Compare the installation options and check the available warranty terms.</p>
    <ul><li>Roof-mounted systems</li></ul>
    <table><tr><th>System</th><th>Capacity</th></tr><tr><td>A</td><td>10 kW</td></tr></table>
    <img src="/solar.jpg" alt="Solar panels on a commercial roof">
    <a href="https://energy.example.org/guide">Energy guidance</a>
  </body>
</html>
"""


def test_geo_request_has_page_bounds():
    assert GeoAuditConfig(url="https://kanhahometutions.com").max_pages == 100
    assert GeoAuditConfig(url="https://kanhahometutions.com", max_pages=500).max_pages == 500
    with pytest.raises(ValidationError):
        GeoAuditConfig(url="https://kanhahometutions.com", max_pages=501)
    with pytest.raises(ValidationError):
        GeoAuditConfig(url="https://kanhahometutions.com", max_pages=0)


def test_vendor_parser_features_drive_geo_signals_and_queries():
    features = _extract_page_features(HTML, "https://brightco.example/")
    score = _score_page(features, technical_score=80.0)
    queries = generate_visibility_queries([features], "https://brightco.example/")

    assert features["schema_entities"][0]["name"] == "BrightCo"
    assert features["has_author"] is True
    assert features["has_publication_date"] is True
    assert features["answer_block_count"] >= 1
    assert score["dimensions"]["authority_and_brand_signals"] > 0
    assert score["dimensions"]["technical_accessibility"] == 80.0
    assert any("BrightCo" in query for query in queries)
    assert len(queries) <= 5


def test_ollama_json_parser_handles_qwen_reasoning_and_fences():
    decoded = _decode_ollama_json(
        '<think>internal reasoning</think>\n```json\n{"pages": []}\n```'
    )
    assert decoded == {"pages": []}


def test_vendor_crawler_must_discover_sitemap(monkeypatch):
    import app.modules.category_check.geo.service as service_module

    def return_no_sitemap(start_url, *, max_pages, include_sitemap, fetcher):
        assert start_url == "https://example.com"
        assert max_pages == 1
        assert include_sitemap is True
        assert callable(fetcher)
        return {"meta": {"sitemap_urls_count": 0}, "summary": {}, "pages": []}

    monkeypatch.setattr(
        service_module.vendor_crawl_site,
        "crawl_site",
        return_no_sitemap,
    )
    with pytest.raises(GeoAuditError, match="sitemap is required"):
        GeoAuditService().run_audit("https://example.com", max_pages=1)


def test_dataforseo_visibility_is_disabled_by_default(monkeypatch):
    from app.modules.category_check.geo.service import _run_dataforseo_visibility

    monkeypatch.setattr(settings, "GEO_DATAFORSEO_ENABLED", False)
    result = _run_dataforseo_visibility(
        ["What is solar energy?"],
        "example.com",
        location_code=2840,
        language_code="en",
    )
    assert result["status"] == "disabled"
    assert result["queries"][0]["status"] == "not_requested"


def test_enabled_dataforseo_call_returns_site_citations(monkeypatch):
    import app.modules.category_check.geo.service as service_module

    calls = []

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "status_code": 20000,
                "tasks": [
                    {
                        "status_code": 20000,
                        "cost": 0.004,
                        "result": [
                            {
                                "datetime": "2026-12-01 10:00:00 +00:00",
                                "items": [
                                    {
                                        "answer": "BrightCo is cited as a source.",
                                        "sources": [
                                            {
                                                "title": "BrightCo guide",
                                                "domain": "www.example.com",
                                                "url": "https://www.example.com/guide",
                                                "snippet": "A useful guide.",
                                            }
                                        ],
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }

    class FakeClient:
        def __init__(self, *, timeout, headers):
            assert timeout == 130.0
            assert headers["Content-Type"] == "application/json"

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def post(self, url, *, json):
            calls.append((url, json))
            return FakeResponse()

    monkeypatch.setattr(settings, "GEO_DATAFORSEO_ENABLED", True)
    monkeypatch.setattr(settings, "DATAFORSEO_LOGIN", "login")
    monkeypatch.setattr(settings, "DATAFORSEO_PASSWORD", "password")
    monkeypatch.setattr(service_module.httpx, "Client", FakeClient)
    result = service_module._run_dataforseo_visibility(
        ["What is solar energy?"],
        "example.com",
        location_code=2840,
        language_code="en",
    )

    assert result["status"] == "completed"
    assert result["queries_cited_domain"] == 1
    assert result["queries"][0]["site_cited"] is True
    assert calls[0][0] == service_module.DATAFORSEO_SCRAPER_ENDPOINT
    assert calls[0][1][0]["target"][0]["keyword"] == "What is solar energy?"
    assert calls[0][1][0]["platform"] == "chat_gpt"


def test_inline_task_publishes_completed_report(monkeypatch):
    import app.modules.category_check.geo.tasks as tasks_module
    from app.modules.category_check.geo.events import GeoEventBus

    states = []
    events = []
    reports = []

    class SuccessfulService:
        def run_audit(self, **kwargs):
            kwargs["on_event"]("crawl_completed", {"pages_done": 2})
            return {"score": 82.5, "coverage": {"pages_discovered": 2, "pages_analyzed": 2}}

    monkeypatch.setattr(tasks_module, "GeoAuditService", SuccessfulService)
    monkeypatch.setattr(
        GeoEventBus,
        "set_state",
        lambda _audit_id, **fields: states.append(fields),
    )
    monkeypatch.setattr(
        GeoEventBus,
        "emit",
        lambda _audit_id, event_type, _payload=None: events.append(event_type),
    )
    monkeypatch.setattr(
        GeoEventBus,
        "set_report",
        lambda _audit_id, report: reports.append(report),
    )
    monkeypatch.setattr(tasks_module, "_persist", lambda *_args: None)
    audit_id = tasks_module.run_audit_inline(
        "geo-test-1",
        "https://example.com",
        max_pages=2,
    )

    assert audit_id == "geo-test-1"
    assert reports[-1]["status"] == "completed"
    assert reports[-1]["score"] == 82.5
    assert "audit_completed" in events
    assert any(state.get("status") == "completed" for state in states)


def test_inline_task_keeps_failure_visible(monkeypatch):
    import app.modules.category_check.geo.tasks as tasks_module
    from app.modules.category_check.geo.events import GeoEventBus

    reports = []
    states = []

    class FailingService:
        def run_audit(self, **kwargs):
            raise GeoAuditError("required sitemap not found")

    monkeypatch.setattr(tasks_module, "GeoAuditService", FailingService)
    monkeypatch.setattr(
        GeoEventBus,
        "set_state",
        lambda _audit_id, **fields: states.append(fields),
    )
    monkeypatch.setattr(GeoEventBus, "emit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        GeoEventBus,
        "set_report",
        lambda _audit_id, report: reports.append(report),
    )
    monkeypatch.setattr(tasks_module, "_persist", lambda *_args: None)
    monkeypatch.setattr(tasks_module.logger, "exception", lambda *_args, **_kwargs: None)
    tasks_module.run_audit_inline("geo-test-2", "https://example.com", max_pages=1)

    assert reports[-1]["status"] == "failed"
    assert "required sitemap not found" in reports[-1]["error"]
    assert any(state.get("status") == "failed" for state in states)
