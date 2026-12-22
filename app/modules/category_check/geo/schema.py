"""Request and response schemas for the GEO website audit API."""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, HttpUrl


class GeoAuditConfig(BaseModel):
    """Request body for starting a GEO website audit."""

    url: HttpUrl = Field(..., description="HTTP or HTTPS URL to audit")
    max_pages: int = Field(
        default=100,
        ge=1,
        le=500,
        description="Maximum sitemap-discovered and linked pages to crawl",
    )
    location_code: int = Field(
        default=2840,
        ge=1,
        description="DataForSEO ChatGPT search location code",
    )
    language_code: str = Field(
        default="en",
        min_length=2,
        max_length=10,
        description="DataForSEO ChatGPT search language code",
    )


class GeoAuditStartedResponse(BaseModel):
    audit_id: str
    status: str
    message: str = "GEO audit started"


class GeoAuditStatusResponse(BaseModel):
    audit_id: str
    status: str
    start_url: str | None = None
    stage: str | None = None
    total_pages: int = 0
    pages_done: int = 0
    pages_failed: int = 0
    error: str | None = None
    events: list[dict[str, Any]] = Field(default_factory=list)


class GeoAuditReportResponse(BaseModel):
    audit_id: str
    status: str
    report: dict[str, Any]
