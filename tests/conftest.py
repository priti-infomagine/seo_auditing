from __future__ import annotations

from pathlib import Path

import pytest

GEO_FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "geo"

RAW_PAGES = {
    "home": "home.raw.html",
    "city": "city.raw.html",
    "policy": "policy.raw.html",
    "login": "login.raw.html",
}


def _read(name: str) -> str:
    path = GEO_FIXTURE_DIR / name
    if not path.exists():
        raise FileNotFoundError(f"missing GEO fixture: {path}")
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        raise ValueError(f"empty GEO fixture: {path}")
    return text


@pytest.fixture
def home_page() -> str:
    return _read(RAW_PAGES["home"])


@pytest.fixture
def city_landing_page() -> str:
    return _read(RAW_PAGES["city"])


@pytest.fixture
def policy_page() -> str:
    return _read(RAW_PAGES["policy"])


@pytest.fixture
def login_page() -> str:
    return _read(RAW_PAGES["login"])


@pytest.fixture
def geo_pages() -> dict[str, dict[str, object]]:
    """Return raw/rendered paths for the four real pages.

    Rendered files are optional at fixture setup time so the raw baseline can run
    before the one-off renderer has been executed. The baseline test records
    missing rendered files explicitly instead of inventing content.
    """
    pages: dict[str, dict[str, object]] = {}
    for name, filename in RAW_PAGES.items():
        raw = GEO_FIXTURE_DIR / filename
        rendered = GEO_FIXTURE_DIR / f"{Path(filename).stem}.rendered.html"
        pages[name] = {
            "raw_path": raw,
            "rendered_path": rendered if rendered.exists() else None,
            "raw_html": _read(filename),
        }
    return pages
