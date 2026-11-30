"""
Scorer Service - Orchestrates all scoring rules and produces SEO score.
"""
from typing import Dict, Any, List, Optional
from app.modules.scorer.services.base_rule import BaseRule
from app.modules.scorer.services.score_calculator import ScoreCalculator
from app.modules.rule_engine.models.rule_result import RuleResult
from app.core.logger import logger


# Import all rule classes
from app.modules.rule_engine.category_rules.on_page import (
    TitleTagRule, MetaDescriptionRule, H1TagRule, HeadingHierarchyRule,
    MetaKeywordsRule, CanonicalUrlRule, RobotsMetaRule
)
from app.modules.rule_engine.category_rules.technical import (
    SSL_CertificateRule, MobileViewportRule, LanguageDeclarationRule,
    CharsetRule, DoctypeRule, SecurityHeadersRule,
    RobotsTxtRule, SitemapRule, StructuredDataRule,
    UrlRule, MobileRule, HttpStatusRule, HreflangRule
)
from app.modules.rule_engine.category_rules.content import (
    WordCountRule, ReadingTimeRule, ParagraphCountRule, TextHtmlRatioRule,
    KeywordInContentRule, DuplicateContentRule, ContentFreshnessRule,
    DuplicateTitlesRule, DuplicateDescriptionsRule, DuplicateH1sRule
)
from app.modules.rule_engine.category_rules.links import (
    InternalLinksRule, ExternalLinksRule, BrokenLinksRule,
    AnchorTextRule, NofollowLinksRule,
    DeadEndPagesRule, FragmentLinkTargetsRule, ExcessiveLinkCountRule,
    NoLocalhostLinksRule, NoLocalFileLinksRule, NoOnclickNavigationRule,
    CleanLinkHrefsRule, NoHttpsDowngradeRule, ValidPhoneEmailLinksRule,
    UrlDepthRule
)
from app.modules.rule_engine.category_rules.images import (
    ImageAltTextRule, ImageSizeRule, LazyLoadingRule, ImageDimensionsRule,
    ResponsiveImagesRule, ImageFormatsRule,
    # New rules (8):
    ImageAltQualityRule, ImageFilenameQualityRule, FigureCaptionsRule,
    InlineSVGSizeRule, PictureFallbackRule, ImageDimensionsSizeRule,
    BrokenImageDetectionRule, CSSBackgroundImagesRule,
)
from app.modules.rule_engine.category_rules.schema import (
    SchemaMarkupPresenceRule,      # schema_001
    SchemaSyntaxValidationRule,    # schema_002
    SchemaTypeValidationRule,      # schema_003
    SchemaRequiredPropertiesRule,  # schema_004
    SchemaContentConsistencyRule,  # schema_005
    OrganizationSchemaRule,        # schema_006
    BreadcrumbSchemaRule,          # schema_007
    ArticleSchemaRule,             # schema_008
    ProductSchemaRule,             # schema_009
    JsonLdFormatRule,              # schema_010
)
from app.modules.rule_engine.category_rules.social import (
    OpenGraphTitleRule,
    OpenGraphDescriptionRule,
    OpenGraphImageRule,
    OpenGraphImageDimensionsRule,
    TwitterCardMetadataRule,
    OpenGraphUrlRule,
    OpenGraphCanonicalConsistencyRule,
    SocialSharingIntegrationRule,
    SocialProfileLinksRule,
    FacebookDomainRule,
)
from app.modules.rule_engine.category_rules.security import (
    XSSProtectionRule,
    # New rules (14):
    TLSConfigurationRule, HSTSHeaderRule, CSPRule, XFrameOptionsRule,
    XContentTypeOptionsRule, PermissionsPolicyRule, ReferrerPolicyRule,
    HTTPSRedirectRule, ExternalLinksSecurityRule, FormHTTPSActionsRule,
    MixedContentRule, NoLeakedSecretsRule, NoPasswordFieldsOnHTTPRule,
    NoProtocolRelativeURLsRule,
    # Legacy rules (keep for backward compat):
    HTTPSRule as LegacyHTTPSRule, SSLCertificateRule, SecurityHeadersRule,
)
from app.modules.rule_engine.category_rules.accessibility import (
    FormLabelsRule,           # a11y_001
    ARIALabelsRule,           # a11y_002
    ColorContrastRule,        # a11y_003
    KeyboardNavigationRule,   # a11y_004
    FocusVisibilityRule,      # a11y_005
    HeadingAccessibilityRule, # a11y_006
    LandmarkRegionsRule,      # a11y_007
    LinkTextAccessibilityRule,# a11y_008
    SkipNavigationLinkRule,   # a11y_009
    ButtonAccessibilityRule,  # a11y_010
    IframeAccessibilityRule,  # a11y_011
    ViewportZoomAccessibilityRule, # a11y_012
)
from app.modules.rule_engine.category_rules.performance import (
    ResponseTimeRule, HTMLSizeRule, MinificationRule, ResourceCountRule,
    CacheHeadersRule, CompressionRule, PageSizeRule, JavaScriptErrorsRule,
    CoreWebVitalsRule,
    # New rules:
    BrotliCompressionRule, PreconnectHintsRule, FontLoadingOptimizationRule,
    LCPOptimizationRule, MinifyInlineCSSRule, HTTP2SupportRule, DOMSizeRule,
    RenderBlockingResourcesRule, LazyLoadingAboveFoldRule, CSSFileSizeRule,
    MinifyInlineJSRule, InlineJSSizeRule, VideoInsteadOfGIFRule,
)
from app.modules.rule_engine.category_rules.eeat import (
    PrivacyPolicyRule, TermsOfServiceRule, AuthorBylineRule,
    AuthorExpertiseRule, ContentDatesRule, PhysicalAddressRule,
    EditorialPolicyRule, TrustSignalsRule, DisclaimersRule,
    AboutPageRule, ContactPageRule, ExternalCitationsRule,
    AffiliateDisclosureRule, YMYLDetectionRule,
)
from app.modules.rule_engine.category_rules.url_structure import ALL_URL_STRUCTURE_RULES
from app.modules.rule_engine.category_rules.html_validation import (
    SingleTitleElementRule,
    SingleMetaDescriptionRule,
    DoctypeDeclarationRule,
    CharacterEncodingRule,
    ValidHeadElementsRule,
    NoscriptInHeadRule,
    SingleHeadElementRule,
    HtmlSizeLimitRule,
    NoPlaceholderTextRule,
)
from app.modules.rule_engine.category_rules.redirect import (
    NoHttpResourcesOnHttpsRule,
    RedirectTypeRule,
    NoHttpRefreshHeaderRule,
    NoJavaScriptRedirectRule,
    NoMetaRefreshRedirectRule,
)
from app.modules.rule_engine.category_rules.i18n import (
    HTMLLangAttributeRule,
    HreflangTagsRule,
    NoHreflangOnNoindexPagesRule,
    HreflangSelfReferenceRule,
)


class ScorerService:
    """
    Orchestrates SEO scoring by running all rules and calculating final score.
    """
    
    def __init__(self, custom_weights: Optional[Dict[str, float]] = None, settings: Any = None):
        """
        Initialize scorer service.
        
        Args:
            custom_weights: Optional custom weights for categories
            settings: Optional settings object with SEO_SCORER_WEIGHTS
        """
        self.score_calculator = ScoreCalculator(weights=custom_weights, settings=settings)
        self.rules = self._load_rules()
    
    def _load_rules(self) -> List[BaseRule]:
        """Load all scoring rules."""
        rules = [
            # On-Page (7 rules)
            TitleTagRule(), MetaDescriptionRule(), H1TagRule(),
            HeadingHierarchyRule(), MetaKeywordsRule(), CanonicalUrlRule(),
            RobotsMetaRule(),
            
            # Technical (12 rules)
            SSL_CertificateRule(), MobileViewportRule(), LanguageDeclarationRule(),
            CharsetRule(), DoctypeRule(),
            RobotsTxtRule(), SitemapRule(), StructuredDataRule(),
            UrlRule(), MobileRule(), HttpStatusRule(), HreflangRule(),
            
            # Content (10 rules)
            WordCountRule(), ReadingTimeRule(), ParagraphCountRule(),
            TextHtmlRatioRule(), KeywordInContentRule(), DuplicateContentRule(),
            ContentFreshnessRule(), DuplicateTitlesRule(), DuplicateDescriptionsRule(),
            DuplicateH1sRule(),
            
            # Links (15 rules)
            InternalLinksRule(), ExternalLinksRule(), BrokenLinksRule(),
            AnchorTextRule(), NofollowLinksRule(),
            DeadEndPagesRule(), FragmentLinkTargetsRule(), ExcessiveLinkCountRule(),
            NoLocalhostLinksRule(), NoLocalFileLinksRule(), NoOnclickNavigationRule(),
            CleanLinkHrefsRule(), NoHttpsDowngradeRule(), ValidPhoneEmailLinksRule(),
            UrlDepthRule(),
            
            # Images (14 rules — 6 original + 8 new)
            ImageAltTextRule(), ImageSizeRule(), LazyLoadingRule(),
            ImageDimensionsRule(), ResponsiveImagesRule(), ImageFormatsRule(),
            ImageAltQualityRule(), ImageFilenameQualityRule(),
            FigureCaptionsRule(), InlineSVGSizeRule(),
            PictureFallbackRule(), ImageDimensionsSizeRule(),
            BrokenImageDetectionRule(), CSSBackgroundImagesRule(),
            
            # Schema (10 rules — 5 core validation + 5 type-specific)
            SchemaMarkupPresenceRule(),           # schema_001
            SchemaSyntaxValidationRule(),         # schema_002
            SchemaTypeValidationRule(),           # schema_003
            SchemaRequiredPropertiesRule(),       # schema_004
            SchemaContentConsistencyRule(),       # schema_005
            OrganizationSchemaRule(),             # schema_006
            BreadcrumbSchemaRule(),               # schema_007
            ArticleSchemaRule(),                  # schema_008
            ProductSchemaRule(),                  # schema_009
            JsonLdFormatRule(),                   # schema_010
            
            # Social (10 rules)
            OpenGraphTitleRule(),
            OpenGraphDescriptionRule(),
            OpenGraphImageRule(),
            OpenGraphImageDimensionsRule(),
            TwitterCardMetadataRule(),
            OpenGraphUrlRule(),
            OpenGraphCanonicalConsistencyRule(),
            SocialSharingIntegrationRule(),
            SocialProfileLinksRule(),
            FacebookDomainRule(),
            
            # Security (14 new rules)
            TLSConfigurationRule(),        # security_007
            HSTSHeaderRule(),              # security_005
            CSPRule(),                     # security_008
            XFrameOptionsRule(),           # security_009
            XContentTypeOptionsRule(),     # security_010
            PermissionsPolicyRule(),       # security_011
            ReferrerPolicyRule(),          # security_012
            HTTPSRedirectRule(),           # security_001
            ExternalLinksSecurityRule(),   # security_013
            FormHTTPSActionsRule(),        # security_014
            MixedContentRule(),            # security_002
            NoLeakedSecretsRule(),         # security_015
            NoPasswordFieldsOnHTTPRule(),  # security_016
            NoProtocolRelativeURLsRule(),  # security_017
            
            # Security (legacy rules - keep for backward compat)
            LegacyHTTPSRule(), SSLCertificateRule(), SecurityHeadersRule(), XSSProtectionRule(),
            
            # Accessibility (12 rules)
            FormLabelsRule(),           # a11y_001
            ARIALabelsRule(),           # a11y_002
            ColorContrastRule(),        # a11y_003
            KeyboardNavigationRule(),   # a11y_004
            FocusVisibilityRule(),      # a11y_005
            HeadingAccessibilityRule(), # a11y_006
            LandmarkRegionsRule(),      # a11y_007
            LinkTextAccessibilityRule(),# a11y_008
            SkipNavigationLinkRule(),   # a11y_009
            ButtonAccessibilityRule(),  # a11y_010
            IframeAccessibilityRule(),  # a11y_011
            ViewportZoomAccessibilityRule(), # a11y_012
            
            # Performance (21 rules - 9 original + 3 extended + 12 new)
            ResponseTimeRule(), HTMLSizeRule(), MinificationRule(),
            ResourceCountRule(), CacheHeadersRule(), CompressionRule(),
            PageSizeRule(), JavaScriptErrorsRule(), CoreWebVitalsRule(),
            BrotliCompressionRule(), PreconnectHintsRule(), FontLoadingOptimizationRule(),
            LCPOptimizationRule(), MinifyInlineCSSRule(), HTTP2SupportRule(), DOMSizeRule(),
            RenderBlockingResourcesRule(), LazyLoadingAboveFoldRule(), CSSFileSizeRule(),
            MinifyInlineJSRule(), InlineJSSizeRule(), VideoInsteadOfGIFRule(),
            
            # EEAT (14 rules — Category 10)
            PrivacyPolicyRule(), TermsOfServiceRule(), AuthorBylineRule(),
            AuthorExpertiseRule(), ContentDatesRule(), PhysicalAddressRule(),
            EditorialPolicyRule(), TrustSignalsRule(), DisclaimersRule(),
            AboutPageRule(), ContactPageRule(), ExternalCitationsRule(),
            AffiliateDisclosureRule(), YMYLDetectionRule(),
            
            # URL Structure (15 rules)
            *[rule_cls() for rule_cls in ALL_URL_STRUCTURE_RULES],

            # HTML Validation (9 rules)
            SingleTitleElementRule(),
            SingleMetaDescriptionRule(),
            DoctypeDeclarationRule(),
            CharacterEncodingRule(),
            ValidHeadElementsRule(),
            NoscriptInHeadRule(),
            SingleHeadElementRule(),
            HtmlSizeLimitRule(),
            NoPlaceholderTextRule(),

            # Internationalization (i18n) (4 rules)
            HTMLLangAttributeRule(),
            HreflangTagsRule(),
            NoHreflangOnNoindexPagesRule(),
            HreflangSelfReferenceRule(),

            # Redirect (5 rules)
            NoHttpResourcesOnHttpsRule(),
            RedirectTypeRule(),
            NoHttpRefreshHeaderRule(),
            NoJavaScriptRedirectRule(),
            NoMetaRefreshRedirectRule(),
        ]
        
        logger.info(f"Loaded {len(rules)} scoring rules")
        return rules
    
    async def score_parsed_data(self, parsed_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Score parsed data from the parser service.
        
        Args:
            parsed_data: Parsed SEO data (from parser service)
            
        Returns:
            Complete SEO score report
        """
        try:
            logger.info("Starting SEO scoring...")
            
            # Prepare rule data: transforms parsed lists into summary dicts that rules expect
            rule_data = self._prepare_rule_data(parsed_data)
            
            # Run all rules
            rule_results = []
            for rule in self.rules:
                try:
                    results = await rule.evaluate(rule_data)
                    rule_results.extend(results)
                except Exception as e:
                    logger.error(f"Error running rule {rule.rule_id}: {e}")
                    # Create synthetic error result so the rule is visible in output
                    from app.modules.rule_engine.models.rule_result import RuleResult, Severity
                    error_result = RuleResult(
                        rule_id=rule.rule_id,
                        name=rule.name,
                        category=rule.category,
                        severity=Severity.ERROR,
                        passed=False,
                        score_impact=0,
                        message=f"Rule evaluation failed: {e}",
                        recommendation="Check rule implementation for data mismatch",
                        tags=rule.tags,
                    )
                    rule_results.append(error_result)
                    continue
            
            logger.info(f"Completed {len(rule_results)} rule evaluations")
            
            # Calculate final score
            score_report = self.score_calculator.calculate_score(rule_results)
            
            # Add raw results for transparency
            score_report["rule_results"] = rule_results
            
            # Map high_issues to warnings for API schema compatibility
            score_report["warnings"] = score_report.pop("high_issues", 0)
            
            # Generate summary and top_issues for API compatibility
            score_report["summary"] = self._generate_summary(score_report, rule_results)
            score_report["top_issues"] = self._get_top_issues(rule_results)
            
            # Convert categories to match API schema
            converted_categories = {}
            for cat_name, cat_data in score_report.get("categories", {}).items():
                converted_categories[cat_name] = self._convert_category_score(cat_name, cat_data)
            score_report["categories"] = converted_categories
            
            logger.info(
                f"SEO Score calculated: {score_report['overall_score']}/100 "
                f"(Grade {score_report['grade']})"
            )
            
            return score_report
        except Exception as ex:
            logger.error(f"ScorerService.score_parsed_data: unhandled error: {ex}", exc_info=True)
            raise
    
    async def score_url(self, url: str, crawl_data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Score a URL (requires crawl data).
        
        Args:
            url: URL to score
            crawl_data: Optional pre-fetched crawl data
            
        Returns:
            Complete SEO score report
        """
        try:
            if not crawl_data:
                raise ValueError("crawl_data is required for scoring")
            
            # Extract parsed data from crawl data
            # The parser service would normally populate a 'data' key
            parsed_data = crawl_data.get("data", crawl_data)
            
            return await self.score_parsed_data(parsed_data)
        except ValueError:
            raise
        except Exception as exc:
            logger.error(f"ScorerService.score_url: error for url={url}: {exc}", exc_info=True)
            raise
    
    def _prepare_rule_data(self, parsed_data):
        """Transform parsed_data into the dict structure that SEO rules expect."""
        from urllib.parse import urlparse
        data = {}
        metadata = parsed_data.get('metadata', {}) or {}
        basic = {'title': '', 'meta_description': '', 'canonical': '', 'robots_meta': '', 'language': '', 'charset': '', 'viewport': '', 'favicon': '', 'word_count': 0}
        for k in basic:
            basic[k] = metadata.get(k, basic[k])
        data['basic'] = basic
        data['seo'] = basic
        data['content'] = parsed_data.get('content', {}) or {}

        headings_list = parsed_data.get('headings', [])
        hd = {'h' + str(i): [] for i in range(1, 7)}
        hd['heading_stats'] = {'is_sequential': True, 'max_level': 0, 'heading_count': 0}
        for h in headings_list:
            if isinstance(h, dict):
                level = h.get('level', 0)
                text = h.get('text', '')
                if 1 <= level <= 6:
                    hd['h' + str(level)].append(text)
                hd['heading_stats']['heading_count'] += 1
                if level > hd['heading_stats']['max_level']:
                    hd['heading_stats']['max_level'] = level
        data['headings'] = hd

        links_list = parsed_data.get('links', [])
        ic = ec = nc = 0
        il = []
        el = []
        broken_internal = []
        broken_external = []
        for link in links_list:
            if isinstance(link, dict):
                is_ext = link.get('link_type') == 'external' or link.get('is_external', False)
                if is_ext:
                    ec += 1
                    el.append(link)
                else:
                    ic += 1
                    il.append(link)
                if link.get('nofollow') or link.get('is_nofollow'):
                    nc += 1
                status = link.get('target_status_code')
                if status is not None and status >= 400:
                    (broken_external if is_ext else broken_internal).append(link)
        data['links'] = {'total_links': len(links_list), 'internal_count': ic, 'external_count': ec, 'nofollow_count': nc, 'internal_links': il, 'external_links': el, 'broken_internal': broken_internal, 'broken_external': broken_external, 'broken_link_data_available': bool(broken_internal or broken_external)}

        images_list = parsed_data.get('images', [])
        wa = 0
        ll = False
        sample = []
        for img in images_list:
            if isinstance(img, dict):
                alt = img.get('alt', '')
                if not alt or not alt.strip():
                    wa += 1
                if img.get('loading', '').strip().lower() == 'lazy':
                    ll = True
                if len(sample) < 20:
                    sample.append({'src': img.get('url', img.get('src', '')), 'alt': alt, 'title': img.get('title', ''), 'width': img.get('width', ''), 'height': img.get('height', ''), 'loading': img.get('loading', ''), 'srcset': img.get('srcset', ''), 'sizes': img.get('sizes', ''), 'file_size': 0})
        data['images'] = {'total_count': len(images_list), 'without_alt': wa, 'with_alt': len(images_list) - wa, 'lazy_loading': ll, 'sample': sample, 'has_alt_text': wa == 0}
        data['media'] = data['images']

        schemas_list = parsed_data.get('schemas', [])
        schema_markup = []
        formats = []
        for schema in schemas_list:
            if isinstance(schema, dict):
                # SchemaData has: format, raw, parsed, types, context, attributes
                schema_format = schema.get('format', 'unknown')
                formats.append(schema_format)
                
                parsed_val = schema.get('parsed', schema.get('raw', {}))
                if isinstance(parsed_val, dict):
                    # Preserve full schema object with all fields
                    schema_obj = dict(parsed_val)
                    schema_obj['format'] = schema_format
                    schema_obj['attributes'] = schema.get('attributes', {})
                    schema_obj['context'] = schema.get('context', '')
                    schema_obj['raw'] = schema.get('raw', '')
                    schema_obj['parsed'] = parsed_val  # Keep reference to parsed object for validation
                    schema_markup.append(schema_obj)
                else:
                    type_val = schema.get('types', [])
                    tn = type_val[0] if type_val else 'Unknown'
                    schema_markup.append({
                        '@type': str(tn),
                        'format': schema_format,
                        'attributes': schema.get('attributes', {}),
                        'parsed': parsed_val,
                    })
            else:
                schema_markup.append({'@type': str(schema), 'format': 'unknown'})
                formats.append('unknown')
        data['structured_data'] = {
            'schema_markup': schema_markup, 
            'schema_count': len(schema_markup),
            'formats': formats
        }

        data['social'] = parsed_data.get('social', {}) or {}
        # EEAT data
        data['eeat'] = parsed_data.get('eeat', {}) or {}
        crawler_data = parsed_data.get('crawler_data', {}) or {}
        rt = crawler_data.get('response_time_ms', 0)
        data['http'] = {'status_code': crawler_data.get('status_code', 0), 'content_type': crawler_data.get('content_type', ''), 'response_time': rt / 1000.0 if rt else 0.0, 'headers': crawler_data.get('headers', {})}
        # Add redirect chain for redirect rules
        data['http']['redirect_chain'] = crawler_data.get('redirect_chain', [])
        # Add network requests for mixed content detection
        data['http']['network_requests'] = crawler_data.get('network_requests', [])
        document = parsed_data.get('document', {}) or {}
        url_str = document.get('url', '') or ''
        pu = urlparse(url_str) if url_str else None
        data['url'] = {'https': url_str.startswith('https://') if url_str else False, 'domain': pu.netloc if pu else '', 'path': pu.path if pu else '', 'query': pu.query if pu else ''}
        data['ssl'] = crawler_data.get('ssl', {}) or {}
        data['performance'] = {}
        data['javascript'] = {}
        data['security_headers'] = {}
        data['robots'] = {}
        data['sitemap'] = {}
        # Add raw HTML for meta/JS redirect detection
        data['html'] = document.get('html', '') or parsed_data.get('html', '')
        return data

    def get_rule_statistics(self) -> Dict[str, Any]:
        """
        Get statistics about loaded rules.
        
        Returns:
            Dictionary with rule statistics
        """
        categories = {}
        for rule in self.rules:
            cat = rule.category
            if cat not in categories:
                categories[cat] = []
            categories[cat].append(rule.rule_id)
        
        return {
            "total_rules": len(self.rules),
            "categories": {
                cat: {"count": len(rules), "rules": rules}
                for cat, rules in categories.items()
            }
        }
    
    def _generate_summary(self, score_report: Dict[str, Any], rule_results: List) -> str:
        """Generate human-readable summary of SEO score."""
        overall_score = score_report.get("overall_score", 0)
        grade = score_report.get("grade", "F")
        total_rules = score_report.get("total_rules", 0)
        total_failed = score_report.get("total_failed", 0)
        critical_issues = score_report.get("critical_issues", 0)
        
        if overall_score >= 90:
            status = "excellent"
        elif overall_score >= 70:
            status = "good"
        elif overall_score >= 50:
            status = "needs improvement"
        else:
            status = "poor"
        
        return (
            f"SEO Score: {overall_score}/100 (Grade {grade}) - {status}. "
            f"Checked {total_rules} rules, {total_failed} issues found "
            f"({critical_issues} critical)."
        )
    
    def _get_top_issues(self, rule_results: List) -> List[Dict[str, Any]]:
        """Get top priority issues (critical and high severity failures) as dicts for API compatibility."""
        from app.modules.rule_engine.models.rule_result import Severity
        
        # Filter failed rules by severity priority
        failed_rules = [r for r in rule_results if not r.passed]
        
        # Sort by severity: CRITICAL > WARNING > INFO > ERROR
        severity_order = {
            Severity.CRITICAL: 0,
            Severity.ERROR: 1,
            Severity.WARNING: 2,
            Severity.INFO: 3,
        }
        
        failed_rules.sort(key=lambda r: severity_order.get(r.severity, 4))
        
        # Return top 10 issues as dicts
        top_issues = []
        for r in failed_rules[:10]:
            top_issues.append({
                "rule_id": r.rule_id,
                "name": r.name,
                "category": r.category,
                "severity": r.severity.value if hasattr(r.severity, 'value') else str(r.severity),
                "passed": r.passed,
                "score_impact": r.score_impact,
                "message": r.message,
                "recommendation": r.recommendation,
                "data": r.data,
                "tags": r.tags,
            })
        return top_issues
    
    def _convert_rule_result(self, r) -> Dict[str, Any]:
        """Convert RuleResult to dict matching RuleResultSchema."""
        return {
            "rule_id": r.rule_id,
            "name": r.name,
            "category": r.category,
            "severity": r.severity.value if hasattr(r.severity, 'value') else str(r.severity),
            "passed": r.passed,
            "score_impact": r.score_impact,
            "message": r.message,
            "recommendation": r.recommendation,
            "data": r.data,
            "tags": r.tags,
        }
    
    def _convert_category_score(self, cat_name: str, cat_data: Dict[str, Any]) -> Dict[str, Any]:
        """Convert category score to match CategoryScoreSchema."""
        return {
            "category": cat_name,
            "score": cat_data.get("score", 0),
            "max_score": cat_data.get("max_score", 100.0),
            "weight": cat_data.get("weight", 0),
            "rules_checked": cat_data.get("rules_checked", 0),
            "rules_passed": cat_data.get("rules_passed", 0),
            "rules_failed": cat_data.get("rules_failed", 0),
            "issues": [self._convert_rule_result(r) for r in cat_data.get("issues", [])],
            "warnings": [self._convert_rule_result(r) for r in cat_data.get("warnings", [])],
            "passed_rules": [self._convert_rule_result(r) for r in cat_data.get("passed_rules", [])],
        }