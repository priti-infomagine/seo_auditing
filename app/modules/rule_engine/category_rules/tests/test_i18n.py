"""Tests for Internationalization (i18n) SEO rules."""
import pytest
from app.modules.rule_engine.category_rules.i18n import (
    HTMLLangAttributeRule,
    HreflangTagsRule,
    NoHreflangOnNoindexPagesRule,
    HreflangSelfReferenceRule,
)
from app.modules.rule_engine.models.rule_result import Severity


class TestHTMLLangAttributeRule:
    @pytest.fixture
    def rule(self):
        return HTMLLangAttributeRule()

    @pytest.mark.asyncio
    async def test_pass_valid_lang(self, rule):
        data = {"head": {"language": "en-US"}}
        results = await rule.evaluate(data)
        assert len(results) == 1
        assert results[0].passed is True
        assert results[0].severity == Severity.PASSED
        assert "en-US" in results[0].message

    @pytest.mark.asyncio
    async def test_pass_simple_lang(self, rule):
        data = {"head": {"language": "en"}}
        results = await rule.evaluate(data)
        assert results[0].passed is True

    @pytest.mark.asyncio
    async def test_fail_missing_lang(self, rule):
        data = {"head": {"language": ""}}
        results = await rule.evaluate(data)
        assert results[0].passed is False
        assert results[0].severity == Severity.WARNING
        assert "missing or empty" in results[0].message

    @pytest.mark.asyncio
    async def test_fail_invalid_lang(self, rule):
        data = {"head": {"language": "invalid-lang-code"}}
        results = await rule.evaluate(data)
        assert results[0].passed is False
        assert "invalid" in results[0].message

    @pytest.mark.asyncio
    async def test_fallback_to_basic(self, rule):
        data = {"head": {}, "basic": {"language": "fr-FR"}}
        results = await rule.evaluate(data)
        assert results[0].passed is True
        assert "fr-FR" in results[0].message


class TestHreflangTagsRule:
    @pytest.fixture
    def rule(self):
        return HreflangTagsRule()

    @pytest.mark.asyncio
    async def test_pass_no_hreflang_single_language(self, rule):
        data = {"hreflang": []}
        results = await rule.evaluate(data)
        assert results[0].passed is True
        assert results[0].severity == Severity.INFO
        assert "single-language" in results[0].message

    @pytest.mark.asyncio
    async def test_pass_valid_hreflang(self, rule):
        data = {
            "hreflang": [
                {"hreflang": "en", "href": "https://example.com/en/"},
                {"hreflang": "hi", "href": "https://example.com/hi/"},
                {"hreflang": "x-default", "href": "https://example.com/"},
            ]
        }
        results = await rule.evaluate(data)
        assert results[0].passed is True
        assert "3 valid entries" in results[0].message

    @pytest.mark.asyncio
    async def test_fail_missing_hreflang_value(self, rule):
        data = {"hreflang": [{"hreflang": "", "href": "https://example.com/en/"}]}
        results = await rule.evaluate(data)
        assert results[0].passed is False
        assert "missing hreflang value" in results[0].message

    @pytest.mark.asyncio
    async def test_fail_invalid_lang_code(self, rule):
        data = {"hreflang": [{"hreflang": "invalid", "href": "https://example.com/en/"}]}
        results = await rule.evaluate(data)
        assert results[0].passed is False
        assert "invalid language code" in results[0].message

    @pytest.mark.asyncio
    async def test_fail_relative_url(self, rule):
        data = {"hreflang": [{"hreflang": "en", "href": "/en/"}]}
        results = await rule.evaluate(data)
        assert results[0].passed is False
        assert "absolute URL" in results[0].message


class TestNoHreflangOnNoindexPagesRule:
    @pytest.fixture
    def rule(self):
        return NoHreflangOnNoindexPagesRule()

    @pytest.mark.asyncio
    async def test_pass_no_noindex_no_hreflang(self, rule):
        data = {"basic": {"robots_meta": "index, follow"}, "seo": {"indexability": {}}, "hreflang": []}
        results = await rule.evaluate(data)
        assert results[0].passed is True

    @pytest.mark.asyncio
    async def test_fail_noindex_with_hreflang(self, rule):
        data = {
            "basic": {"robots_meta": "noindex, follow"},
            "seo": {"indexability": {"noindex": True}},
            "hreflang": [{"hreflang": "en", "href": "https://example.com/en/"}]
        }
        results = await rule.evaluate(data)
        assert results[0].passed is False
        assert "noindex page declares hreflang" in results[0].message

    @pytest.mark.asyncio
    async def test_pass_noindex_no_hreflang(self, rule):
        data = {
            "basic": {"robots_meta": "noindex, follow"},
            "seo": {"indexability": {"noindex": True}},
            "hreflang": []
        }
        results = await rule.evaluate(data)
        assert results[0].passed is True


class TestHreflangSelfReferenceRule:
    @pytest.fixture
    def rule(self):
        return HreflangSelfReferenceRule()

    @pytest.mark.asyncio
    async def test_pass_self_reference_present(self, rule):
        data = {
            "hreflang": [
                {"hreflang": "en", "href": "https://example.com/en/"},
                {"hreflang": "hi", "href": "https://example.com/hi/"},
            ],
            "basic": {"canonical": "https://example.com/en/"},
            "url": {"normalized_url": "https://example.com/en/"}
        }
        results = await rule.evaluate(data)
        assert results[0].passed is True
        assert "Self-referencing hreflang present" in results[0].message

    @pytest.mark.asyncio
    async def test_pass_no_hreflang_single_language(self, rule):
        data = {"hreflang": [], "basic": {"canonical": "https://example.com/en/"}}
        results = await rule.evaluate(data)
        assert results[0].passed is True
        assert "not applicable" in results[0].message

    @pytest.mark.asyncio
    async def test_fail_missing_self_reference(self, rule):
        data = {
            "hreflang": [{"hreflang": "hi", "href": "https://example.com/hi/"}],
            "basic": {"canonical": "https://example.com/en/"},
            "url": {"normalized_url": "https://example.com/en/"}
        }
        results = await rule.evaluate(data)
        assert results[0].passed is False
        assert "Missing self-referencing hreflang" in results[0].message

    @pytest.mark.asyncio
    async def test_url_normalization(self, rule):
        """Test that trailing slash normalization works."""
        data = {
            "hreflang": [{"hreflang": "en", "href": "https://example.com/en"}],  # no trailing slash
            "basic": {"canonical": "https://example.com/en/"},  # with trailing slash
            "url": {"normalized_url": "https://example.com/en/"}
        }
        results = await rule.evaluate(data)
        assert results[0].passed is True


class TestI18nCategory:
    """Integration test for all i18n rules."""

    @pytest.mark.asyncio
    async def test_all_rules_load(self):
        from app.modules.scorer.services.scorer_service import ScorerService
        service = ScorerService()
        rule_ids = [r.rule_id for r in service.rules]
        
        expected = {"i18n_001", "i18n_002", "i18n_003", "i18n_004"}
        assert expected.issubset(set(rule_ids))

    @pytest.mark.asyncio
    async def test_all_rules_have_i18n_category(self):
        from app.modules.scorer.services.scorer_service import ScorerService
        service = ScorerService()
        i18n_rules = [r for r in service.rules if r.category == "i18n"]
        assert len(i18n_rules) == 4

    @pytest.mark.asyncio
    async def test_score_calculator_includes_category(self):
        from app.modules.scorer.services.score_calculator import ScoreCalculator
        calc = ScoreCalculator()
        assert "i18n" in calc.DEFAULT_WEIGHTS
        assert calc.DEFAULT_WEIGHTS["i18n"] == 0.02
        assert calc.CATEGORY_MAP.get("i18n") == "i18n"