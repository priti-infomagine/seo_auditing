from fastapi import APIRouter

from app.api.endpoints.v1.auth.router import router as auth_router
from app.api.endpoints.v1.health.router import router as health_router
from app.api.endpoints.v1.crawler.router import router as crawler_router
from app.api.endpoints.v1.audit.router import router as audit_router
from app.api.endpoints.v1.streaming_audit import router as streaming_audit_router
from app.api.endpoints.v1.parser.router import router as parser_router
from app.api.endpoints.v1.scorer.router import router as scorer_router
from app.api.endpoints.v1.config.router import router as config_router
from app.modules.chat.router import router as chat_router
from app.modules.audit.api import audit_detail_router
from app.modules.reports.router import router as reports_router
from app.modules.payment.router import router as payment_router
from app.modules.separate_checks.google_lighthouse_check.router import (
    router as lighthouse_router,
)
from app.modules.separate_checks.robots_check.router import (
    router as robots_router,
)
from app.modules.separate_checks.sitemap_check.router import (
    router as sitemap_router,
)
from app.modules.separate_checks.link_analysis.router import (
    router as link_analysis_router,
)
from app.modules.separate_checks.bulk_status.router import (
    router as bulk_status_router,
)
from app.modules.separate_checks.meta_check.router import router as meta_router
from app.modules.separate_checks.backlink_analysis.router import (
    router as backlink_analysis_router,
)
from app.modules.separate_checks.redirect_check.router import (
    router as redirect_check_router,
)
from app.modules.separate_checks.schema_generation.router import (
    router as schema_generation_router,
)
from app.modules.separate_checks.serp_rank_check.router import (
    router as serp_rank_check_router,
)
from app.modules.category_check.core_seo.router import (
    router as core_seo_router,
)
from app.modules.category_check.mobile.router import router as mobile_router
from app.modules.category_check.content.router import (
    router as content_router,
)
from app.modules.category_check.geo.router import router as geo_router
from app.api.endpoints.v1.contact.router import router as contact_router
from app.api.endpoints.v1.subscribe.router import router as subscribe_router
from app.modules.claude_seo_audit.router import router as claude_seo_audit_router

router = APIRouter()

router.include_router(auth_router, prefix="/auth", tags=["Auth"])
router.include_router(health_router, prefix="/health", tags=["Health"])
router.include_router(crawler_router, prefix="/crawler", tags=["Crawler"])
router.include_router(audit_router, prefix="/audit", tags=["Audit"])
router.include_router(streaming_audit_router, prefix="/streaming-audit", tags=["Streaming Audit"])
router.include_router(audit_detail_router, prefix="/audits", tags=["Audit (Read)"])
router.include_router(parser_router, prefix="/parser", tags=["Parser"])
router.include_router(scorer_router, prefix="/scorer", tags=["Scorer"])
router.include_router(config_router, prefix="/config/ignore-patterns", tags=["Config"])
router.include_router(chat_router, prefix="/chat", tags=["Chat"])
router.include_router(reports_router, prefix="/reports", tags=["Reports"])
router.include_router(payment_router, prefix="/plans", tags=["Plans"])
router.include_router(lighthouse_router, prefix="/lighthouse", tags=["Lighthouse"])
router.include_router(robots_router, prefix="/robots", tags=["Robots"])
router.include_router(sitemap_router, prefix="/sitemap", tags=["Sitemap"])
router.include_router(link_analysis_router, prefix="/link-analysis", tags=["Link Analysis"])
router.include_router(meta_router, prefix="/meta", tags=["Meta Metadata"])
router.include_router(backlink_analysis_router, prefix="/backlinks", tags=["Backlink Analysis"])
router.include_router(bulk_status_router, prefix="/bulk-status", tags=["Bulk Status"])
router.include_router(redirect_check_router, prefix="/redirect-check", tags=["Redirect Check"])
router.include_router(schema_generation_router, prefix="/schema", tags=["Schema Generation"])
router.include_router(serp_rank_check_router, prefix="/serp", tags=["SERP Rank Check"])
router.include_router(core_seo_router, prefix="/category-check", tags=["Core SEO"])
router.include_router(content_router, prefix="/category-check", tags=["Content"])
router.include_router(mobile_router, prefix="/mobile", tags=["Mobile"])
router.include_router(geo_router, prefix="/geo-check", tags=["GEO Audit"])
router.include_router(contact_router, prefix="/contact", tags=["Contact"])
router.include_router(subscribe_router, prefix="/subscribe", tags=["Subscribe"])
router.include_router(claude_seo_audit_router, prefix="", tags=["Claude SEO Audit"])

__all__ = ["router"]