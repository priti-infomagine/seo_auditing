from fastapi import APIRouter, HTTPException

from .schemas import AuditRequest, AuditResponse
from .service import run_full_audit

router = APIRouter(prefix="/audit/claude-seo", tags=["Claude SEO Audit"])


@router.post("/full", response_model=AuditResponse)
def full_audit(request: AuditRequest):
    """
    Run a full SEO audit on a website using claude-seo scripts with
    Chromium/Playwright rendering. No vendor code is modified.
    """
    try:
        return run_full_audit(
            url=str(request.url),
            max_pages=request.max_pages,
            render_mode=request.render_mode,
            timeout_ms=request.timeout_ms,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
