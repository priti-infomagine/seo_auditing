from pydantic import BaseModel, HttpUrl, Field
from typing import Optional, List, Dict, Any


class AuditRequest(BaseModel):
    url: HttpUrl
    max_pages: int = Field(default=10, ge=1, le=100, description="Max pages to audit")
    render_mode: str = Field(default="always", description="always | auto | never")
    timeout_ms: int = Field(default=30000, ge=5000, le=120000)


class PageAuditResult(BaseModel):
    url: str
    status_code: Optional[int]
    render_engine: Optional[str]
    render_ms: Optional[float]
    mode_used: str
    is_spa: Optional[bool]
    title: Optional[str]
    technical_checks: Dict[str, Any]
    agentic_checks: Dict[str, Any]
    error: Optional[str]


class AuditResponse(BaseModel):
    target_url: str
    pages_audited: int
    total_time_seconds: float
    results: List[PageAuditResult]
