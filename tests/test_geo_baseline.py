from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.modules.category_check.geo.geo_check_service import extract_page_features

REPORT_PATH = Path("reports/geo_baseline_current.json")
PLACEHOLDER_URL = "https://geo-fixture.invalid/{name}"


def _features(html: str, url: str) -> dict:
    return extract_page_features(
        html,
        url,
        status_code=200,
        redirect_chain=[],
        content_type="text/html; charset=utf-8",
    )


def _summary(features: dict) -> dict:
    return {
        "title": features.get("title"),
        "word_count": features.get("word_count"),
        "paragraph_count": features.get("paragraph_count"),
        "heading_outline_length": len(features.get("heading_outline") or []),
        "question_headings": features.get("question_headings"),
        "list_count": features.get("list_count"),
        "table_count": features.get("table_count"),
        "image_count": features.get("image_count"),
        "images_with_alt": features.get("images_with_alt"),
        "external_citation_count": features.get("external_citation_count"),
        "answer_block_count": features.get("answer_block_count"),
        "short_paragraph_ratio": features.get("short_paragraph_ratio"),
        "schema_entity_count": len(features.get("schema_entities") or []),
        "has_author": features.get("has_author"),
        "has_publication_date": features.get("has_publication_date"),
        "canonical": features.get("canonical"),
        "robots": features.get("robots"),
    }


def test_baseline_records_raw_and_rendered_current_features(geo_pages: dict) -> None:
    """Record current feature values from the real raw and rendered HTML.

    These are provisional observations, not assertions about correct counts. The
    user must confirm the correct word/paragraph counts by hand. Rendered files
    are optional here so the raw baseline can run before the one-off renderer has
    been executed; missing rendered files are recorded explicitly.
    """
    pages: dict[str, dict] = {}
    for name, entry in geo_pages.items():
        raw_path = entry["raw_path"]
        raw_html = entry["raw_html"]
        rendered_path = entry["rendered_path"]
        fixture_dir = Path(raw_path).parent

        urls_path = fixture_dir / "urls.json"
        manifest_path = fixture_dir / "render_manifest.json"
        urls = json.loads(urls_path.read_text(encoding="utf-8")) if urls_path.exists() else {}
        manifest = (
            json.loads(manifest_path.read_text(encoding="utf-8"))
            if manifest_path.exists()
            else {"pages": {}}
        )
        requested_url = urls.get(name) or PLACEHOLDER_URL.format(name=name)
        rendered_url = (
            manifest.get("pages", {}).get(name, {}).get("final_url") or requested_url
        )

        raw_entry = {
            "file": str(raw_path),
            "url": requested_url,
            "url_source": "urls.json" if name in urls else "placeholder (URLs not provided)",
            "features": _summary(_features(raw_html, requested_url)),
        }

        if rendered_path:
            rendered_html = Path(rendered_path).read_text(encoding="utf-8")
            rendered_entry = {
                "file": str(rendered_path),
                "url": rendered_url,
                "url_source": "render_manifest.json final_url"
                if name in manifest.get("pages", {})
                else "requested URL",
                "features": _summary(_features(rendered_html, rendered_url)),
            }
        else:
            rendered_entry = {"file": str(rendered_path), "missing": True}

        pages[name] = {"raw": raw_entry, "rendered": rendered_entry}

    snapshot = {
        "generated_by": "tests/test_geo_baseline.py",
        "provisional": True,
        "note": (
            "Current implementation values, recorded for comparison. "
            "word_count is full visible text; paragraph_count is non-empty <p> count. "
            "These are not authoritative expected values."
        ),
        "pages": pages,
    }

    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")

    missing_rendered = [name for name, entry in pages.items() if entry["rendered"].get("missing")]
    if missing_rendered:
        pytest.skip(
            "rendered fixtures missing for "
            f"{', '.join(missing_rendered)}; run scripts/render_geo_pages.py with the four URLs"
        )

    for name, entry in pages.items():
        raw = entry["raw"]["features"]
        assert isinstance(raw["word_count"], int)
        assert isinstance(raw["paragraph_count"], int)
        assert raw["word_count"] >= 0
        assert raw["paragraph_count"] >= 0

    for name, entry in pages.items():
        features = entry["rendered"]["features"]
        assert isinstance(features["word_count"], int)
        assert isinstance(features["paragraph_count"], int)
