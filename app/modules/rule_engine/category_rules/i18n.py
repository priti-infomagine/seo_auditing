"""
Internationalization (i18n) SEO Rules.

Validates language declaration, hreflang annotations, and international targeting.
"""
from typing import Any, Dict, List
import re

from app.modules.scorer.services.base_rule import BaseRule
from app.modules.rule_engine.models.rule_result import RuleResult, Severity


# BCP 47 language tag regex (simplified but practical)
# Matches: en, en-US, en-GB, zh-Hans, zh-Hant, hi-IN, etc.
BCP47_REGEX = re.compile(r'^[a-z]{2,3}(-[A-Z]{2}|-[a-z]{4})?$', re.IGNORECASE)


def is_valid_language_code(code: str) -> bool:
    """Validate BCP 47 language code."""
    if not code:
        return False
    code = code.strip().lower()
    if code == "x-default":
        return True
    return bool(BCP47_REGEX.match(code))


class HTMLLangAttributeRule(BaseRule):
    """HTML document should declare its primary language using the lang attribute."""
    rule_id = "i18n_001"
    name = "HTML Lang Attribute"
    category = "i18n"
    description = "HTML document must declare its primary language via <html lang=\"...\">"
    weight = 1.0
    tags = ["i18n", "language", "accessibility", "html"]

    async def evaluate(self, data: Dict[str, Any]) -> List[RuleResult]:
        # Check head.language (built from metadata.language or document.language)
        head = data.get("head", {}) or {}
        language = head.get("language", "") or ""
        
        # Also check basic for language as fallback
        if not language:
            basic = data.get("basic", {}) or {}
            language = basic.get("language", "") or ""
        
        # Check seo as another fallback
        if not language:
            seo = data.get("seo", {}) or {}
            language = seo.get("language", "") or ""
        
        if not language or not language.strip():
            return [self._create_result(
                passed=False,
                message="HTML lang attribute is missing or empty",
                severity=Severity.WARNING,
                score_impact=-5,
                recommendation="Add lang attribute to <html> tag (e.g., <html lang=\"en\">)",
                data={"language": language, "valid": False},
            )]
        
        language = language.strip()
        
        if not is_valid_language_code(language):
            return [self._create_result(
                passed=False,
                message=f"HTML lang attribute has invalid value: {language}",
                severity=Severity.WARNING,
                score_impact=-3,
                recommendation="Use valid BCP 47 language code (e.g., en, en-US, hi-IN, zh-Hans)",
                data={"language": language, "valid": False},
            )]
        
        return [self._create_result(
            passed=True,
            message=f"HTML lang attribute declared: {language}",
            severity=Severity.PASSED,
            score_impact=0,
            data={"language": language, "valid": True},
        )]


class HreflangTagsRule(BaseRule):
    """Page should declare alternate language/regional versions using hreflang."""
    rule_id = "i18n_002"
    name = "Hreflang Tags"
    category = "i18n"
    description = "Page should declare alternate versions for different languages/regions via hreflang"
    weight = 0.8
    tags = ["i18n", "hreflang", "international", "targeting"]

    async def evaluate(self, data: Dict[str, Any]) -> List[RuleResult]:
        hreflang = data.get("hreflang", []) or []
        
        if not hreflang:
            # No hreflang tags - acceptable for single-language sites
            return [self._create_result(
                passed=True,
                message="No hreflang annotations (acceptable for single-language site)",
                severity=Severity.INFO,
                score_impact=0,
                data={"hreflang_count": 0, "has_hreflang": False},
            )]
        
        issues = []
        valid_entries = 0
        details = {"hreflang_count": len(hreflang), "entries": []}
        
        for entry in hreflang:
            if not isinstance(entry, dict):
                continue
            
            lang = entry.get("hreflang", "").strip().lower()
            href = entry.get("href", "").strip()
            
            entry_valid = True
            entry_issues = []
            
            # Validate language code
            if not lang:
                entry_valid = False
                entry_issues.append("missing hreflang value")
            elif not is_valid_language_code(lang):
                entry_valid = False
                entry_issues.append(f"invalid language code: {lang}")
            
            # Validate URL
            if not href:
                entry_valid = False
                entry_issues.append("missing href")
            elif not href.startswith(("http://", "https://")):
                entry_valid = False
                entry_issues.append("href must be absolute URL")
            
            if entry_valid:
                valid_entries += 1
            else:
                issues.extend(entry_issues)
            
            details["entries"].append({
                "hreflang": lang,
                "href": href,
                "valid": entry_valid,
                "issues": entry_issues
            })
        
        if issues:
            return [self._create_result(
                passed=False,
                message=f"Hreflang issues: {', '.join(set(issues))}",
                severity=Severity.WARNING,
                score_impact=-3,
                recommendation="Ensure all hreflang entries have valid language codes and absolute URLs",
                data=details,
            )]
        
        return [self._create_result(
            passed=True,
            message=f"Hreflang properly configured ({valid_entries} valid entries)",
            severity=Severity.PASSED,
            score_impact=0,
            data=details,
        )]


class NoHreflangOnNoindexPagesRule(BaseRule):
    """Noindex pages should not participate in hreflang relationships."""
    rule_id = "i18n_003"
    name = "No Hreflang on Noindex Pages"
    category = "i18n"
    description = "Pages marked noindex should not declare hreflang or be referenced by hreflang"
    weight = 1.0
    tags = ["i18n", "hreflang", "noindex", "indexability"]

    async def evaluate(self, data: Dict[str, Any]) -> List[RuleResult]:
        hreflang = data.get("hreflang", []) or []
        
        # Check if current page is noindex
        is_noindex = False
        
        # Check basic robots_meta
        basic = data.get("basic", {}) or {}
        robots_meta = basic.get("robots_meta", "").lower()
        if "noindex" in robots_meta:
            is_noindex = True
        
        # Check seo indexability
        seo = data.get("seo", {}) or {}
        indexability = seo.get("indexability", {}) or {}
        if indexability.get("noindex") is True:
            is_noindex = True
        
        issues = []
        details = {"current_page_noindex": is_noindex, "hreflang_count": len(hreflang)}
        
        # Issue 1: Current page is noindex but has hreflang declarations
        if is_noindex and hreflang:
            issues.append("noindex page declares hreflang annotations")
            details["issue_type"] = "noindex_with_hreflang"
        
        # Issue 2: Current page's hreflang points to noindex URLs
        # Note: This requires cross-page check which is complex.
        # For now, we flag if we can detect it from available data.
        # The referenced URLs' indexability would need to be checked separately.
        # We can at least check if any referenced URL matches known noindex patterns.
        
        # Check for x-robots-tag in http headers (another way to detect noindex)
        http = data.get("http", {}) or {}
        headers = http.get("headers", {}) or {}
        x_robots = headers.get("x-robots-tag", "").lower() or headers.get("X-Robots-Tag", "").lower()
        if "noindex" in x_robots:
            is_noindex = True
            details["noindex_source"] = "x-robots-tag"
        
        if issues:
            return [self._create_result(
                passed=False,
                message=f"Hreflang on noindex page: {', '.join(issues)}",
                severity=Severity.WARNING,
                score_impact=-5,
                recommendation="Remove hreflang annotations from noindex pages. Ensure hreflang targets are indexable.",
                data=details,
            )]
        
        return [self._create_result(
            passed=True,
            message="No hreflang on noindex page issues detected",
            severity=Severity.PASSED,
            score_impact=0,
            data=details,
        )]


class HreflangSelfReferenceRule(BaseRule):
    """Page should include a self-referencing hreflang annotation."""
    rule_id = "i18n_004"
    name = "Hreflang Self-Reference"
    category = "i18n"
    description = "Each localized page should include itself in its hreflang set"
    weight = 0.5
    tags = ["i18n", "hreflang", "self-reference", "completeness"]

    async def evaluate(self, data: Dict[str, Any]) -> List[RuleResult]:
        hreflang = data.get("hreflang", []) or []
        
        if not hreflang:
            # No hreflang - not applicable for single-language sites
            return [self._create_result(
                passed=True,
                message="No hreflang annotations (self-reference not applicable)",
                severity=Severity.INFO,
                score_impact=0,
                data={"has_hreflang": False, "has_self_reference": False},
            )]
        
        # Get current page URL (canonical preferred, fallback to normalized_url)
        url_info = data.get("url", {}) or {}
        canonical = data.get("basic", {}).get("canonical", "") or ""
        current_url = canonical or url_info.get("normalized_url", "") or url_info.get("url", "") or ""
        
        if not current_url:
            return [self._create_result(
                passed=False,
                message="Cannot determine current page URL for self-reference check",
                severity=Severity.WARNING,
                score_impact=-2,
                recommendation="Ensure page URL is available for hreflang validation",
                data={"has_self_reference": False, "current_url": ""},
            )]
        
        # Normalize URLs for comparison
        def normalize_url(url: str) -> str:
            """Basic URL normalization for comparison."""
            if not url:
                return ""
            # Remove trailing slash, fragments, normalize
            url = url.rstrip('/')
            # Remove fragment
            if '#' in url:
                url = url.split('#')[0]
            return url.lower()
        
        current_normalized = normalize_url(current_url)
        
        has_self = False
        self_entry = None
        
        for entry in hreflang:
            if not isinstance(entry, dict):
                continue
            href = entry.get("href", "").strip()
            if normalize_url(href) == current_normalized:
                has_self = True
                self_entry = entry
                break
        
        details = {
            "current_url": current_url,
            "hreflang_count": len(hreflang),
            "has_self_reference": has_self,
            "self_entry": self_entry
        }
        
        if not has_self:
            return [self._create_result(
                passed=False,
                message="Missing self-referencing hreflang annotation",
                severity=Severity.WARNING,
                score_impact=-3,
                recommendation=f"Add self-referencing hreflang: <link rel=\"alternate\" hreflang=\"...\" href=\"{current_url}\" />",
                data=details,
            )]
        
        return [self._create_result(
            passed=True,
            message="Self-referencing hreflang present",
            severity=Severity.PASSED,
            score_impact=0,
            data=details,
        )]


__all__ = [
    "HTMLLangAttributeRule",
    "HreflangTagsRule",
    "NoHreflangOnNoindexPagesRule",
    "HreflangSelfReferenceRule",
]