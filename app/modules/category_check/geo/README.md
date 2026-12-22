# GEO website audit

The GEO audit is a separate queued pipeline under `/api/v1/category-check/geo`.
It uses the unmodified `vendor/claude-seo` crawler, parser, and agent-readiness
checker. The sitemap is required; crawl size defaults to 100 pages and is capped
at 500.

## Endpoints

- `POST /api/v1/category-check/geo/crawl` starts an audit.
- `GET /api/v1/category-check/geo/status/{audit_id}` returns progress.
- `GET /api/v1/category-check/geo/report/{audit_id}` returns the completed report.
- `WS /api/v1/category-check/geo/ws/{audit_id}` streams events and the final report.

Example request:

```json
{
  "url": "https://example.com",
  "max_pages": 100,
  "location_code": 2840,
  "language_code": "en"
}
```

Visibility questions are derived automatically from crawled titles and headings.
The default DataForSEO location is the United States; callers can override the
location and language in the request.

## Configuration

- Apply database migrations with `alembic upgrade head`.
- Ollama semantic review samples up to 10 pages; deterministic page checks cover
  the full crawl. `GEO_OLLAMA_TIMEOUT_SECONDS` defaults to 120.
- Paid DataForSEO ChatGPT citation calls are disabled by default. Set
  `GEO_DATAFORSEO_ENABLED=true` and configure `DATAFORSEO_LOGIN` and
  `DATAFORSEO_PASSWORD` to enable calls. An enabled audit may make up to five
  billable visibility requests.

The weighted GEO score is a prioritization heuristic, not a predicted citation
rate. `/llms.txt` is reported for completeness but does not affect the score.
