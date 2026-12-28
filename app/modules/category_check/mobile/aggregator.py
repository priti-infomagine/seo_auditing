"""
Site-wide mobile analysis.

Aggregates per-page mobile rule results into a SiteMobileSummary:
per-rule pass/warn/fail/not-evaluated counts and percentages, affected
URLs (capped), grouped identical issues (same rule + selector signature
or stylesheet hash), cross-page viewport variants, site-level
separate-mobile-site and dynamic-serving findings, top fixes ordered by
severity x pages affected, and coverage.

All aggregation functions are pure over in-memory page-result dicts so
they are easy to test. Loading of page results from Redis/DB is handled
by the caller (pipeline / persistence), never by loading raw HTML.
"""
from __future__ import annotations

from typing import Any

from .constants import RULESET_VERSION, SITE_SCORE_PARTIAL_COVERAGE
from .models import (
    RuleGroup,
    SiteMobileSummary,
    TopFix,
)

_MAX_AFFECTED_URLS = 10
_MAX_GROUPS = 25

_SEVERITY_WEIGHT = {"critical": 3, "warning": 2, "info": 1, "passed": 0}


def _rule_severity(rule_id: str, rule_name: str, details: dict[str, Any]) -> str:
    """Infer severity from rule result details, defaulting by rule family."""
    explicit = details.get("severity")
    if explicit in _SEVERITY_WEIGHT:
        return str(explicit)
    critical_rules = {
        "viewport_present",
        "viewport_width",
        "viewport_zoom",
        "horizontal_overflow",
    }
    return "critical" if rule_id in critical_rules else "warning"


def _signature(result: dict[str, Any]) -> str:
    """Build a grouping signature: rule_id + selector signature or stylesheet hash."""
    rule_id = result.get("rule_id", "")
    details = result.get("details", {}) or {}
    offenders = details.get("offenders") or []
    if offenders:
        sig = "|".join(str(o.get("selector", "")) for o in offenders[:3])
        return f"{rule_id}:selector:{sig}"
    sheets = details.get("sheets") or []
    if sheets:
        hashes = "|".join(str(s.get("content_hash", "")) for s in sheets[:3])
        return f"{rule_id}:stylesheet:{hashes}"
    return f"{rule_id}:page-level"


def _severity_of(result: dict[str, Any]) -> str:
    status = result.get("status", "")
    return {
        "fail": "critical",
        "warn": "warning",
        "not_evaluated": "info",
        "pass": "passed",
    }.get(status, "info")


def aggregate_site(
    page_results: list[dict[str, Any]],
    total_pages: int,
    start_url: str = "",
) -> SiteMobileSummary:
    """Build a SiteMobileSummary from per-page mobile results.

    Args:
        page_results: Serialized PageMobileResult dicts (rule results
            included). Each dict: url, rule_results[{rule_id, rule_name,
            status, score, details}], page_score, evaluated_count,
            total_count, status.
        total_pages: Total pages discovered in the audit (including
            failed / not-evaluated pages).
        start_url: The audit seed URL.

        Returns:
        SiteMobileSummary with rule aggregates, issue groups, viewport
        variants, site-level findings, top fixes, coverage.
    """
    summary = SiteMobileSummary(
        audit_id="",
        start_url=start_url,
        total_pages=total_pages,
    )

    evaluated_pages = 0

    # Per-rule accumulators.
    rule_stats: dict[str, dict[str, Any]] = {}
    # rule_id -> list of (url, result) for affected URLs.
    rule_affected: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    # signature -> group data.
    groups: dict[str, dict[str, Any]] = {}
    # viewport value -> set of pages.
    viewport_pages: dict[str, list[str]] = {}
    # Site-level flags.
    separate_mobile_site = False
    dynamic_serving = False
    site_findings: list[dict[str, Any]] = []

    for page in page_results:
        url = page.get("url", "")
        status = page.get("status", "completed")
        evaluated_count = page.get("evaluated_count", 0)

        if evaluated_count > 0:
            evaluated_pages += 1

        for result in page.get("rule_results", []) or []:
            rule_id = result.get("rule_id", "")
            rule_name = result.get("rule_name", "")
            res_status = result.get("status", "")
            details = result.get("details", {}) or {}

            stat = rule_stats.setdefault(
                rule_id,
                {
                    "rule_id": rule_id,
                    "rule_name": rule_name,
                    "pass": 0,
                    "warn": 0,
                    "fail": 0,
                    "not_evaluated": 0,
                    "total": 0,
                    "percent_pass": 0.0,
                    "affected_urls": [],
                    "affected_total": 0,
                },
            )
            stat["total"] += 1
            stat[res_status] = stat.get(res_status, 0) + 1

            # Affected URLs = pages where the rule did not pass.
            if res_status != "pass":
                stat["affected_urls"].append(url)
                rule_affected.setdefault(rule_id, []).append((url, result))

            # Group identical issues.
            if res_status in ("warn", "fail"):
                sig = _signature(result)
                group = groups.setdefault(
                    sig,
                    {
                        "rule_id": rule_id,
                        "rule_name": rule_name,
                        "signature": sig,
                        "issue_type": "stylesheet"
                        if "stylesheet" in sig
                        else ("selector" if offenders_present(details) else "page-level"),
                        "pages": [],
                        "sample_url": url,
                        "details": details,
                    },
                )
                if url not in group["pages"]:
                    group["pages"].append(url)

            # Viewport variants.
            if rule_id in ("viewport_present", "viewport_width", "viewport_zoom"):
                vp = details.get("viewport_meta") or details.get("viewport_meta_raw")
                if vp:
                    viewport_pages.setdefault(str(vp), []).append(url)

            # Site-level findings.
            if rule_id == "mobile_redirect":
                if details.get("separate_mobile_url"):
                    separate_mobile_site = True
                    site_findings.append(
                        {
                            "type": "separate_mobile_site",
                            "url": url,
                            "desktop_url": details.get("desktop_url"),
                            "mobile_url": details.get("mobile_url"),
                        }
                    )
                if details.get("homepage_redirect"):
                    site_findings.append(
                        {
                            "type": "mobile_homepage_redirect",
                            "url": url,
                            "desktop_url": details.get("desktop_url"),
                            "mobile_url": details.get("mobile_url"),
                        }
                    )
            if rule_id == "content_parity":
                vary = details.get("vary") or ""
                if "user-agent" in vary.lower():
                    dynamic_serving = True
                    site_findings.append(
                        {
                            "type": "dynamic_serving",
                            "url": url,
                            "vary": vary,
                        }
                    )

    # Finalize per-rule stats.
    for rule_id, stat in rule_stats.items():
        total = stat["total"] or 1
        stat["percent_pass"] = round(stat["pass"] / total * 100, 1)
        affected = stat["affected_urls"]
        stat["affected_total"] = len(affected)
        stat["affected_urls"] = affected[:_MAX_AFFECTED_URLS]
        summary.rule_aggregates[rule_id] = stat

    # Finalize groups.
    group_list: list[RuleGroup] = []
    for sig, g in groups.items():
        group_list.append(
            RuleGroup(
                rule_id=g["rule_id"],
                rule_name=g["rule_name"],
                signature=sig,
                issue_type=g["issue_type"],
                pages=g["pages"][:_MAX_AFFECTED_URLS],
                page_count=len(g["pages"]),
                sample_url=g["sample_url"],
                details=g["details"],
            )
        )
    group_list.sort(key=lambda g: g.page_count, reverse=True)
    summary.issue_groups = group_list[:_MAX_GROUPS]

    # Viewport variants (values differing across pages).
    viewport_variants: list[dict[str, Any]] = []
    for vp, pages in viewport_pages.items():
        if len(pages) > 1 or len(viewport_pages) > 1:
            viewport_variants.append(
                {"viewport": vp, "page_count": len(pages), "pages": pages[:_MAX_AFFECTED_URLS]}
            )
    summary.viewport_variants = viewport_variants

    # Site-level findings.
    summary.separate_mobile_site = separate_mobile_site
    summary.dynamic_serving = dynamic_serving
    summary.site_level_findings = site_findings

    # Top fixes ordered by severity x pages affected.
    top_fixes = _build_top_fixes(rule_affected)
    summary.top_fixes = top_fixes

    # Coverage.
    coverage = round(evaluated_pages / total_pages, 4) if total_pages else 0.0
    summary.evaluated_pages = evaluated_pages
    summary.coverage = coverage
    summary.coverage_label = (
        "partial" if coverage < SITE_SCORE_PARTIAL_COVERAGE else "complete"
    )

    return summary


def offenders_present(details: dict[str, Any]) -> bool:
    return bool(details.get("offenders"))


def _build_top_fixes(
    rule_affected: dict[str, list[tuple[str, dict[str, Any]]]],
) -> list[TopFix]:
    fixes: list[TopFix] = []
    for rule_id, entries in rule_affected.items():
        # Deduplicate pages per rule.
        pages: list[str] = []
        seen: set[str] = set()
        sample_result: dict[str, Any] | None = None
        for url, result in entries:
            if url not in seen:
                seen.add(url)
                pages.append(url)
                if sample_result is None:
                    sample_result = result
        if not sample_result:
            continue
        details = sample_result.get("details", {}) or {}
        severity = _rule_severity(rule_id, sample_result.get("rule_name", ""), details)
        fix = TopFix(
            rule_id=rule_id,
            rule_name=sample_result.get("rule_name", ""),
            severity=severity,
            pages_affected=len(pages),
            total_pages=len(pages),
            suggestion=details.get("fix", "Review affected pages."),
            details={
                "pages": pages[:_MAX_AFFECTED_URLS],
                "sample_message": sample_result.get("message", ""),
            },
        )
        fixes.append(fix)
    fixes.sort(key=lambda f: (_SEVERITY_WEIGHT.get(f.severity, 0), f.pages_affected), reverse=True)
    return fixes


__all__ = [
    "aggregate_site",
    "offenders_present",
]
