from __future__ import annotations

"""
Redirect Validation Rules.

Checks for redirect chain quality, mixed content, and client-side redirect issues.
"""

import re
from typing import Any, Dict, List

from app.modules.scorer.services.base_rule import BaseRule
from app.modules.rule_engine.models.rule_result import RuleResult, Severity


class NoHttpResourcesOnHttpsRule(BaseRule):
    """Check for HTTP resources loaded on HTTPS pages (mixed content)."""
    rule_id = "redirect_001"
    name = "No HTTP Resources on HTTPS"
    category = "redirect"
    description = "HTTPS pages must not load resources (images, scripts, stylesheets, iframes) over HTTP"
    weight = 1.2
    tags = ["critical", "redirect", "mixed_content"]

    _MIXED_CONTENT_RE = re.compile(
        r'<(img|script|iframe|video|audio|source)\b[^>]*?\bsrc=["\'](http://[^"\']+)["\']'
        r'|<(link)\b[^>]*?\bhref=["\'](http://[^"\']+)["\']',
        re.IGNORECASE,
    )

    async def evaluate(self, data: Dict[str, Any]) -> List[RuleResult]:
        if not data.get("url", {}).get("https", False):
            return [self._create_result(
                passed=True,
                message="Page is not HTTPS, skipping mixed content check",
                severity=Severity.INFO,
                score_impact=0,
            )]

        seen_urls: set[str] = set()
        unique_issues: List[Dict[str, Any]] = []

        # 1. Check browser network requests
        http = data.get("http", {})
        network_requests = http.get("network_requests", [])
        for req in network_requests:
            req_url = req.get("url", "")
            if req_url.startswith("http://") and req_url not in seen_urls:
                seen_urls.add(req_url)
                unique_issues.append({
                    "resource_url": req_url,
                    "resource_type": req.get("resource_type", "unknown"),
                    "source": "network",
                })

        # 2. Check DOM for http:// resources
        html = data.get("html", "")
        if html:
            for issue in self._check_dom_mixed_content(html):
                url = issue["resource_url"]
                if url not in seen_urls:
                    seen_urls.add(url)
                    unique_issues.append(issue)

        if not unique_issues:
            return [self._create_result(
                passed=True,
                message="No HTTP resources found on HTTPS page",
                severity=Severity.PASSED,
                score_impact=0,
                data={"checked_network": bool(network_requests), "checked_dom": bool(html)},
            )]

        return [self._create_result(
            passed=False,
            message=f"Found {len(unique_issues)} HTTP resource(s) on HTTPS page",
            severity=Severity.CRITICAL,
            score_impact=-8,
            recommendation="Update all resource URLs to HTTPS or use relative paths. Enable HTTPS for all assets.",
            data={"mixed_content": unique_issues, "count": len(unique_issues)},
        )]

    @classmethod
    def _check_dom_mixed_content(cls, html: str) -> List[Dict[str, Any]]:
        """Check HTML for http:// resource references in a single pass."""
        issues: List[Dict[str, Any]] = []
        for match in cls._MIXED_CONTENT_RE.finditer(html):
            if match.group(1):
                resource_type, url = match.group(1).lower(), match.group(2)
            else:
                resource_type, url = match.group(3).lower(), match.group(4)

            issues.append({
                "resource_url": url,
                "resource_type": resource_type,
                "source": "dom",
            })
        return issues


class RedirectTypeRule(BaseRule):
    """Verify redirect chain uses appropriate status codes."""
    rule_id = "redirect_002"
    name = "Redirect Type"
    category = "redirect"
    description = "Verify redirect chain uses appropriate status codes (301/308 for permanent, 302/307 for temporary)"
    weight = 1.0
    tags = ["warning", "redirect", "redirects"]

    _PERMANENT_CODES = frozenset({301, 308})
    _TEMPORARY_CODES = frozenset({302, 307})

    async def evaluate(self, data: Dict[str, Any]) -> List[RuleResult]:
        redirect_chain = data.get("http", {}).get("redirect_chain", [])
        chain_len = len(redirect_chain)

        if not chain_len:
            return [self._create_result(
                passed=True,
                message="No redirect chain detected",
                severity=Severity.PASSED,
                score_impact=0,
            )]

        temp_redirects: List[Dict[str, Any]] = []
        permanent_redirects: List[Dict[str, Any]] = []
        issues: List[str] = []

        for hop in redirect_chain:
            status = hop.get("status_code", 0)
            from_url = hop.get("url") or hop.get("from", "unknown")
            to_url = hop.get("location") or hop.get("to", "unknown")

            if status in self._PERMANENT_CODES:
                permanent_redirects.append({"from": from_url, "to": to_url, "status": status})
            elif status in self._TEMPORARY_CODES:
                temp_redirects.append({"from": from_url, "to": to_url, "status": status})
                issues.append(f"Temporary redirect ({status}) from {from_url} to {to_url}")
            elif 300 <= status < 400:
                issues.append(f"Unusual redirect status {status} from {from_url} to {to_url}")

        if chain_len > 3:
            issues.append(f"Redirect chain has {chain_len} hops (recommended: max 3)")

        if not issues:
            return [self._create_result(
                passed=True,
                message=f"All {chain_len} redirect(s) are permanent (301/308)",
                severity=Severity.PASSED,
                score_impact=0,
                data={"redirect_count": chain_len, "permanent": len(permanent_redirects), "temporary": 0},
            )]

        if temp_redirects:
            return [self._create_result(
                passed=False,
                message=f"Found {len(temp_redirects)} temporary redirect(s) in chain",
                severity=Severity.WARNING,
                score_impact=-3,
                recommendation="Use 301/308 permanent redirects for canonicalization (HTTP→HTTPS, www→non-www). Reserve 302/307 for truly temporary changes.",
                data={
                    "redirect_count": chain_len,
                    "temporary": temp_redirects,
                    "permanent": permanent_redirects,
                    "issues": issues,
                },
            )]

        return [self._create_result(
            passed=False,
            message=f"Redirect chain issues: {'; '.join(issues)}",
            severity=Severity.INFO,
            score_impact=-1,
            recommendation="Review redirect chain for excessive hops or unusual status codes",
            data={"redirect_count": chain_len, "issues": issues},
        )]


class NoHttpRefreshHeaderRule(BaseRule):
    """Check for non-standard HTTP Refresh header."""
    rule_id = "redirect_003"
    name = "No HTTP Refresh Header"
    category = "redirect"
    description = "Page must not use non-standard HTTP Refresh header for redirects"
    weight = 0.8
    tags = ["warning", "redirect", "redirects"]

    async def evaluate(self, data: Dict[str, Any]) -> List[RuleResult]:
        headers = data.get("http", {}).get("headers", {})
        refresh_header = next(
            (v for k, v in headers.items() if k.lower() == "refresh" and v),
            "",
        )

        if not refresh_header:
            return [self._create_result(
                passed=True,
                message="No HTTP Refresh header found",
                severity=Severity.PASSED,
                score_impact=0,
            )]

        return [self._create_result(
            passed=False,
            message=f"HTTP Refresh header detected: {refresh_header}",
            severity=Severity.WARNING,
            score_impact=-4,
            recommendation="Replace Refresh header with standard 301/302 redirect using Location header",
            data={"refresh_header": refresh_header},
        )]


class NoJavaScriptRedirectRule(BaseRule):
    """Check for client-side JavaScript redirects."""
    rule_id = "redirect_004"
    name = "No JavaScript Redirect"
    category = "redirect"
    description = "Page must not use client-side JavaScript redirects (window.location)"
    weight = 1.0
    tags = ["critical", "redirect", "redirects"]

    _SCRIPT_BLOCK_RE = re.compile(r'<script\b[^>]*>(.*?)</script>', re.IGNORECASE | re.DOTALL)

    # Single combined regex replacing 12 individual patterns
    _JS_REDIRECT_RE = re.compile(
        r'\b(?:(?:window|document|self|top)\.)?location'
        r'(?:\.href\s*=\s*|\.(?:replace|assign)\s*\(\s*|\s*=\s*)'
        r'["\'][^"\']+["\']',
        re.IGNORECASE,
    )

    # Combined inline onload redirect check
    _INLINE_ONLOAD_RE = re.compile(
        r'\bonload\s*=\s*["\'][^"\']*\b(?:window\.)?location(?:\.href)?\b[^"\']*["\']',
        re.IGNORECASE,
    )

    async def evaluate(self, data: Dict[str, Any]) -> List[RuleResult]:
        network_requests = data.get("http", {}).get("network_requests", [])
        if not network_requests:
            return [self._create_result(
                passed=True,
                message="Browser data not available, skipping JavaScript redirect check",
                severity=Severity.INFO,
                score_impact=0,
            )]

        html = data.get("html", "")
        js_redirects = self._detect_js_redirects(html) if html else []

        if not js_redirects:
            return [self._create_result(
                passed=True,
                message="No JavaScript redirects detected",
                severity=Severity.PASSED,
                score_impact=0,
                data={"scripts_checked": True},
            )]

        return [self._create_result(
            passed=False,
            message=f"Found {len(js_redirects)} JavaScript redirect(s)",
            severity=Severity.CRITICAL,
            score_impact=-2,
            recommendation="Move redirect logic to server-side (301/302 HTTP redirect). JavaScript redirects waste crawl budget and may not be followed by search engines.",
            data={"redirects": js_redirects, "count": len(js_redirects)},
        )]

    def _detect_js_redirects(self, html: str) -> List[Dict[str, Any]]:
        """Detect JavaScript redirect patterns in HTML."""
        redirects = []

        # Extract script content using the class regex
        for match in self._SCRIPT_BLOCK_RE.finditer(html):
            script_content = match.group(1)
            for m in self._JS_REDIRECT_RE.finditer(script_content):
                redirects.append({
                    "pattern": "location.href/replace/assign",
                    "match": m.group(0)[:200],
                    "context": script_content[max(0, m.start()-50):m.end()+50],
                })

        # Also check inline event handlers
        for m in self._INLINE_ONLOAD_RE.finditer(html):
            redirects.append({
                "pattern": "inline onload",
                "match": m.group(0)[:200],
                "context": m.group(0),
            })

        return redirects


# from __future__ import annotations

# import re
# from typing import Any, Dict, List

# from app.modules.scorer.services.base_rule import BaseRule
# from app.modules.rule_engine.models.rule_result import RuleResult, Severity


# class NoHttpResourcesOnHttpsRule(BaseRule):
#     """Check for HTTP resources loaded on HTTPS pages (mixed content)."""
#     rule_id = "redirect_001"
#     name = "No HTTP Resources on HTTPS"
#     category = "redirect"
#     description = "HTTPS pages must not load resources (images, scripts, stylesheets, iframes) over HTTP"
#     weight = 1.2
#     tags = ["critical", "redirect", "mixed_content"]

#     async def evaluate(self, data: Dict[str, Any]) -> List[RuleResult]:
#         # Check if page is HTTPS
#         url_info = data.get("url", {})
#         if not url_info.get("https", False):
#             return [self._create_result(
#                 passed=True,
#                 message="Page is not HTTPS, skipping mixed content check",
#                 severity=Severity.INFO,
#                 score_impact=0,
#             )]

#         issues: List[Dict[str, Any]] = []

#         # Check browser network requests
#         http = data.get("http", {})
#         network_requests = http.get("network_requests", [])
#         for req in network_requests:
#             req_url = req.get("url", "")
#             if req_url.startswith("http://"):
#                 issues.append({
#                     "resource_url": req_url,
#                     "resource_type": req.get("resource_type", "unknown"),
#                     "source": "network",
#                 })

#         # Fallback: DOM check for http:// resources
#         html = data.get("html", "")
#         dom_issues = self._check_dom_mixed_content(html)
#         issues.extend(dom_issues)

#         if not issues:
#             return [self._create_result(
#                 passed=True,
#                 message="No HTTP resources found on HTTPS page",
#                 severity=Severity.PASSED,
#                 score_impact=0,
#                 data={"checked_network": bool(network_requests), "checked_dom": bool(html)},
#             )]

#         # Deduplicate by URL
#         seen = set()
#         unique_issues = []
#         for issue in issues:
#             url = issue.get("resource_url", "")
#             if url not in seen:
#                 seen.add(url)
#                 unique_issues.append(issue)

#         return [self._create_result(
#             passed=False,
#             message=f"Found {len(unique_issues)} HTTP resource(s) on HTTPS page",
#             severity=Severity.CRITICAL,
#             score_impact=-8,
#             recommendation="Update all resource URLs to HTTPS or use relative paths. Enable HTTPS for all assets.",
#             data={"mixed_content": unique_issues, "count": len(unique_issues)},
#         )]

#     @staticmethod
#     def _check_dom_mixed_content(html: str) -> List[Dict[str, Any]]:
#         """Check HTML for http:// resource references."""
#         issues = []
#         patterns = [
#             (r'<img[^>]+src=["\'](http://[^"\']+)["\']', "img"),
#             (r'<script[^>]+src=["\'](http://[^"\']+)["\']', "script"),
#             (r'<link[^>]+href=["\'](http://[^"\']+)["\']', "link"),
#             (r'<iframe[^>]+src=["\'](http://[^"\']+)["\']', "iframe"),
#             (r'<video[^>]+src=["\'](http://[^"\']+)["\']', "video"),
#             (r'<audio[^>]+src=["\'](http://[^"\']+)["\']', "audio"),
#             (r'<source[^>]+src=["\'](http://[^"\']+)["\']', "source"),
#         ]
#         for pattern, resource_type in patterns:
#             for match in re.finditer(pattern, html, re.IGNORECASE):
#                 issues.append({
#                     "resource_url": match.group(1),
#                     "resource_type": resource_type,
#                     "source": "dom",
#                 })
#         return issues


# class RedirectTypeRule(BaseRule):
#     """Verify redirect chain uses appropriate status codes."""
#     rule_id = "redirect_002"
#     name = "Redirect Type"
#     category = "redirect"
#     description = "Verify redirect chain uses appropriate status codes (301/308 for permanent, 302/307 for temporary)"
#     weight = 1.0
#     tags = ["warning", "redirect", "redirects"]

#     async def evaluate(self, data: Dict[str, Any]) -> List[RuleResult]:
#         redirect_chain = data.get("http", {}).get("redirect_chain", [])

#         if not redirect_chain:
#             return [self._create_result(
#                 passed=True,
#                 message="No redirect chain detected",
#                 severity=Severity.PASSED,
#                 score_impact=0,
#             )]

#         temp_redirects = []
#         permanent_redirects = []
#         issues = []

#         for hop in redirect_chain:
#             status = hop.get("status_code", 0)
#             from_url = hop.get("url", hop.get("from", "unknown"))
#             to_url = hop.get("location", hop.get("to", "unknown"))

#             if status in (301, 308):
#                 permanent_redirects.append({"from": from_url, "to": to_url, "status": status})
#             elif status in (302, 307):
#                 temp_redirects.append({"from": from_url, "to": to_url, "status": status})
#                 issues.append(f"Temporary redirect ({status}) from {from_url} to {to_url}")
#             elif 300 <= status < 400:
#                 issues.append(f"Unusual redirect status {status} from {from_url} to {to_url}")

#         # Check for redirect chains longer than 3 hops
#         if len(redirect_chain) > 3:
#             issues.append(f"Redirect chain has {len(redirect_chain)} hops (recommended: max 3)")

#         if not issues and not temp_redirects:
#             return [self._create_result(
#                 passed=True,
#                 message=f"All {len(redirect_chain)} redirect(s) are permanent (301/308)",
#                 severity=Severity.PASSED,
#                 score_impact=0,
#                 data={"redirect_count": len(redirect_chain), "permanent": len(permanent_redirects), "temporary": 0},
#             )]

#         if temp_redirects:
#             return [self._create_result(
#                 passed=False,
#                 message=f"Found {len(temp_redirects)} temporary redirect(s) in chain",
#                 severity=Severity.WARNING,
#                 score_impact=-3,
#                 recommendation="Use 301/308 permanent redirects for canonicalization (HTTP→HTTPS, www→non-www). Reserve 302/307 for truly temporary changes.",
#                 data={"redirect_count": len(redirect_chain), "temporary": temp_redirects, "permanent": permanent_redirects, "issues": issues},
#             )]

#         return [self._create_result(
#             passed=False,
#             message=f"Redirect chain issues: {'; '.join(issues)}",
#             severity=Severity.INFO,
#             score_impact=-1,
#             recommendation="Review redirect chain for excessive hops or unusual status codes",
#             data={"redirect_count": len(redirect_chain), "issues": issues},
#         )]


# class NoHttpRefreshHeaderRule(BaseRule):
#     """Check for non-standard HTTP Refresh header."""
#     rule_id = "redirect_003"
#     name = "No HTTP Refresh Header"
#     category = "redirect"
#     description = "Page must not use non-standard HTTP Refresh header for redirects"
#     weight = 0.8
#     tags = ["warning", "redirect", "redirects"]

#     async def evaluate(self, data: Dict[str, Any]) -> List[RuleResult]:
#         headers = data.get("http", {}).get("headers", {})

#         refresh_header = headers.get("refresh", "")
#         if not refresh_header:
#             return [self._create_result(
#                 passed=True,
#                 message="No HTTP Refresh header found",
#                 severity=Severity.PASSED,
#                 score_impact=0,
#             )]

#         return [self._create_result(
#             passed=False,
#             message=f"HTTP Refresh header detected: {refresh_header}",
#             severity=Severity.WARNING,
#             score_impact=-4,
#             recommendation="Replace Refresh header with standard 301/302 redirect using Location header",
#             data={"refresh_header": refresh_header},
#         )]


# class NoJavaScriptRedirectRule(BaseRule):
#     """Check for client-side JavaScript redirects."""
#     rule_id = "redirect_004"
#     name = "No JavaScript Redirect"
#     category = "redirect"
#     description = "Page must not use client-side JavaScript redirects (window.location)"
#     weight = 1.0
#     tags = ["critical", "redirect", "redirects"]

#     # Patterns for JavaScript redirects
#     JS_REDIRECT_PATTERNS = [
#         r'window\.location\s*=\s*["\'][^"\']+["\']',
#         r'window\.location\.href\s*=\s*["\'][^"\']+["\']',
#         r'window\.location\.replace\s*\(\s*["\'][^"\']+["\']\s*\)',
#         r'window\.location\.assign\s*\(\s*["\'][^"\']+["\']\s*\)',
#         r'document\.location\s*=\s*["\'][^"\']+["\']',
#         r'document\.location\.href\s*=\s*["\'][^"\']+["\']',
#         r'location\s*=\s*["\'][^"\']+["\']',
#         r'location\.href\s*=\s*["\'][^"\']+["\']',
#         r'location\.replace\s*\(\s*["\'][^"\']+["\']\s*\)',
#         r'location\.assign\s*\(\s*["\'][^"\']+["\']\s*\)',
#         r'self\.location\s*=\s*["\'][^"\']+["\']',
#         r'top\.location\s*=\s*["\'][^"\']+["\']',
#     ]

#     async def evaluate(self, data: Dict[str, Any]) -> List[RuleResult]:
#         # Check if browser data available (network_requests indicates browser crawl)
#         http = data.get("http", {})
#         network_requests = http.get("network_requests", [])

#         if not network_requests:
#             return [self._create_result(
#                 passed=True,
#                 message="Browser data not available, skipping JavaScript redirect check",
#                 severity=Severity.INFO,
#                 score_impact=0,
#             )]

#         html = data.get("html", "")
#         js_redirects = self._detect_js_redirects(html)

#         if not js_redirects:
#             return [self._create_result(
#                 passed=True,
#                 message="No JavaScript redirects detected",
#                 severity=Severity.PASSED,
#                 score_impact=0,
#                 data={"scripts_checked": True},
#             )]

#         return [self._create_result(
def _detect_js_redirects(self, html: str) -> List[Dict[str, Any]]:
        """Detect JavaScript redirect patterns in HTML."""
        redirects = []

        # Extract script content using the class regex
        for match in self._SCRIPT_BLOCK_RE.finditer(html, re.IGNORECASE | re.DOTALL):
            script_content = match.group(1)
            for m in self._JS_REDIRECT_RE.finditer(script_content, re.IGNORECASE):
                redirects.append({
                    "pattern": "location.href/replace/assign",
                    "match": m.group(0)[:200],
                    "context": script_content[max(0, m.start()-50):m.end()+50],
                })

        # Also check inline event handlers
        for m in self._INLINE_ONLOAD_RE.finditer(html, re.IGNORECASE):
            redirects.append({
                "pattern": "inline onload",
                "match": m.group(0)[:200],
                "context": m.group(0),
            })

        return redirects


class NoMetaRefreshRedirectRule(BaseRule):
    """Check for meta refresh redirects."""
    rule_id = "redirect_005"
    name = "No Meta Refresh Redirect"
    category = "redirect"
    description = "Page must not use <meta http-equiv='refresh'> for redirects"
    weight = 0.8
    tags = ["warning", "redirect", "redirects"]

    async def evaluate(self, data: Dict[str, Any]) -> List[RuleResult]:
        html = data.get("html", "")

        meta_redirects = self._detect_meta_refresh(html)

        if not meta_redirects:
            return [self._create_result(
                passed=True,
                message="No meta refresh redirects detected",
                severity=Severity.PASSED,
                score_impact=0,
            )]

        # Separate immediate (delay=0) vs delayed
        immediate = [m for m in meta_redirects if m.get("delay", 0) == 0]
        delayed = [m for m in meta_redirects if m.get("delay", 0) > 0]

        issues = []
        if immediate:
            issues.append(f"{len(immediate)} immediate meta refresh redirect(s)")
        if delayed:
            issues.append(f"{len(delayed)} delayed meta refresh redirect(s) (poor UX)")

        return [self._create_result(
            passed=False,
            message=f"Meta refresh redirect(s) found: {'; '.join(issues)}",
            severity=Severity.WARNING,
            score_impact=-5,
            recommendation="Replace meta refresh with server-side 301/302 redirect. Meta refresh returns 200 OK first, delaying crawler discovery and hurting UX.",
            data={"redirects": meta_redirects, "immediate_count": len(immediate), "delayed_count": len(delayed)},
        )]

    @staticmethod
    def _detect_meta_refresh(html: str) -> List[Dict[str, Any]]:
        """Detect <meta http-equiv='refresh'> tags with URL."""
        redirects = []

        # Pattern to match meta refresh tags
        pattern = r'<meta[^>]+http-equiv\s*=\s*["\']?refresh["\']?[^>]*content\s*=\s*["\']([^"\']*)["\']'
        for match in re.finditer(pattern, html, re.IGNORECASE):
            content = match.group(1)
            # Parse content like "0; url=https://example.com/" or "5;url=https://example.com/"
            delay = 0
            url = None

            parts = [p.strip() for p in content.split(";")]
            if parts:
                try:
                    delay = int(parts[0])
                except ValueError:
                    delay = 0

            for part in parts[1:]:
                if part.lower().startswith("url="):
                    url = part[4:].strip().strip('"\'')
                    break

            if url:
                redirects.append({
                    "delay": delay,
                    "url": url,
                    "raw_content": content,
                    "type": "immediate" if delay == 0 else "delayed",
                })

        return redirects