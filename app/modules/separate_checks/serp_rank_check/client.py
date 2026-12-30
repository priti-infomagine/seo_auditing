"""Dedicated DataForSEO client for the SERP rank-check module.

This is intentionally kept separate from the backlink-analysis
client so that SERP-specific request/response shapes do not
bleed into backlink code and vice-versa.

Key differences from ``backlink_analysis.data_for_seo_client``:

* Accepts ``location_name`` and ``language_name`` **strings**
  (e.g. ``"United States"``, ``"English"``) directly — no
  integer ``location_code`` / ``language_code`` lookup is
  needed.  ``language_name`` also accepts an ISO 639-1 code
  (e.g. ``"en"``), which is sent as ``language_code``; full
  names are sent as ``language_name``.  An optional integer
  ``location_code`` may be supplied instead of (or in
  preference to) ``location_name``; when provided it takes
  precedence so that ambiguous names such as ``"Jaipur"`` resolve
  to a single, exact location.  ``location_name`` and
  ``location_code`` are **never sent together** — the provider
  rejects requests that include both.
* Raises typed exceptions (``SerpProvider4xx``, ``SerpProvider5xx``,
  ``SerpProviderTimeout``) so the caller can classify errors and
  decide on retry behaviour.  An empty response body is **not**
  treated as an error — it simply means "no results for this
  keyword", which is a successful (not failed) outcome.
"""
from __future__ import annotations

import base64
import re
from typing import Any

import httpx

from app.core.config import settings

from .exceptions import (
    SerpProvider4xx,
    SerpProvider5xx,
    SerpProviderTimeout,
)

RETRYABLE_STATUS = {429, 500, 502, 503, 504}

_LANGUAGE_CODE_RE = re.compile(r"^[a-z]{2}(-[A-Z]{2})?$", re.IGNORECASE)


def _is_language_code(value: str) -> bool:
    return bool(_LANGUAGE_CODE_RE.fullmatch(value))


class SERPDataForSEOConfigurationError(RuntimeError):
    """DataForSEO credentials are missing."""


class SERPDataForSEOClient:
    """Async client for the DataForSEO Google Organic Live Advanced API.

    A single instance owns one reusable ``httpx.AsyncClient``
    connection pool.  Call ``aclose()`` during application shutdown
    to release the pool cleanly.
    """

    BASE_URL = "https://api.dataforseo.com/v3"

    def __init__(
        self,
        login: str,
        password: str,
        timeout: float = 30.0,
        max_attempts: int = 3,
    ):
        token = base64.b64encode(
            f"{login}:{password}".encode()
        ).decode()
        self._headers = {
            "Authorization": f"Basic {token}",
            "Content-Type": "application/json",
        }
        self._timeout = timeout
        self._max_attempts = max_attempts
        self._client: httpx.AsyncClient | None = None

    # ── connection-pool management ─────────────────────────

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                headers=self._headers,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    # ── API methods ─────────────────────────────────────────

    async def serp_google_organic_live_advanced(
        self,
        *,
        keyword: str,
        location_name: str | None = None,
        location_code: int | None = None,
        language_name: str,
        device: str,
        depth: int,
    ) -> dict[str, Any]:
        """Call the Google Organic Live Advanced endpoint.

        Returns the raw response body (a dict with ``status_code``,
        ``tasks``, ``cost`` etc.).  The caller is responsible for
        validating the body's ``status_code`` and extracting results.

        ``location_code`` and ``location_name`` are mutually exclusive
        location specifiers.  When ``location_code`` is provided it
        takes precedence and ``location_name`` is omitted; otherwise
        ``location_name`` is sent.  This lets callers target an
        exact location by integer code, avoiding the ambiguity of
        names such as ``"Jaipur"`` (which may match a City *and* a
        Sub District).

        This client targets the Google live advanced endpoint, which
        does not support ``stop_crawl_on_match`` or the
        ``target_search_mode`` / ``find_targets_in`` parameters that
        require it; those requests are rejected with 40501.

        Raises ``SerpProviderTimeout`` on transport / timeout errors
        and ``SerpProvider4xx`` / ``SerpProvider5xx`` on HTTP status
        errors.
        """
        task: dict[str, Any] = {
            "keyword": keyword,
            "device": device,
            "depth": depth,
        }
        # Accept either a DataForSEO language name ("English") or
        # an ISO 639-1 code ("en"); DataForSEO requires the two
        # forms in different fields.
        if _is_language_code(language_name):
            task["language_code"] = language_name.lower()
        else:
            task["language_name"] = language_name
        # Send exactly one location specifier.  location_code takes
        # precedence so an exact integer target wins over an ambiguous
        # name; DataForSEO rejects requests that include both.
        if location_code is not None:
            task["location_code"] = location_code
        elif location_name is not None:
            task["location_name"] = location_name
        payload = [task]
        return await self._post_with_retries(
            "/serp/google/organic/live/advanced", payload
        )

    async def serp_google_locations(
        self,
        *,
        country: str | None = None,
    ) -> dict[str, Any]:
        """Fetch the list of Google locations from DataForSEO.

        Calls ``GET /serp/google/locations`` (all locations) or
        ``GET /serp/google/locations/{country}`` when a country ISO
        code is supplied (e.g. ``"in"``, ``"us"``).

        Returns the raw response body.  The caller extracts
        ``tasks[0].result``.  Retries on transient transport / 5xx
        responses and raises the same typed exceptions as the organic
        call.
        """
        endpoint = "/serp/google/locations"
        if country:
            endpoint = f"{endpoint}/{country}"
        return await self._get_with_retries(endpoint)

    # ── internals ───────────────────────────────────────────

    async def _post_with_retries(
        self,
        endpoint: str,
        payload: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """POST with retry-on-transient.

        Non-retryable HTTP errors (4xx) and exhausted retries
        propagate as typed exceptions that the service layer
        can classify.
        """
        import asyncio

        last_exc: Exception | None = None
        for attempt in range(1, self._max_attempts + 1):
            try:
                client = self._get_client()
                response = await client.post(
                    f"{self.BASE_URL}{endpoint}",
                    json=payload,
                )
                if (
                    response.status_code in RETRYABLE_STATUS
                    and attempt < self._max_attempts
                ):
                    await asyncio.sleep(2 ** (attempt - 1))
                    continue
                response.raise_for_status()
                body = response.json()
                if not isinstance(body, dict):
                    raise TypeError(
                        "DataForSEO returned a non-object JSON response"
                    )
                return body
            except httpx.TimeoutException as exc:
                last_exc = exc
                if attempt < self._max_attempts:
                    await asyncio.sleep(2 ** (attempt - 1))
                    continue
                raise SerpProviderTimeout(
                    f"DataForSEO timeout: {exc}"
                ) from exc
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < self._max_attempts:
                    await asyncio.sleep(2 ** (attempt - 1))
                    continue
                raise SerpProviderTimeout(
                    f"DataForSEO connection error: {exc}"
                ) from exc
            except httpx.HTTPStatusError as exc:
                status_code = (
                    exc.response.status_code if exc.response else 0
                )
                # Include the response body in the error message
                # so callers can see DataForSEO's status_message.
                detail = ""
                if exc.response is not None:
                    try:
                        err_body = exc.response.json()
                        if isinstance(err_body, dict):
                            msg = err_body.get("status_message", "")
                            if msg:
                                detail = f": {msg}"
                    except Exception:  # noqa: BLE001
                        detail = ""
                if (
                    status_code in RETRYABLE_STATUS
                    and attempt < self._max_attempts
                ):
                    await asyncio.sleep(2 ** (attempt - 1))
                    continue
                if 500 <= status_code < 600:
                    raise SerpProvider5xx(
                        f"DataForSEO HTTP {status_code}{detail}"
                    ) from exc
                raise SerpProvider4xx(
                    f"DataForSEO HTTP {status_code}{detail}"
                ) from exc
        if last_exc is not None:
            raise SerpProviderTimeout(str(last_exc)) from last_exc
        raise SerpProvider5xx("DataForSEO request exhausted retries")

    async def _get_with_retries(
        self,
        endpoint: str,
    ) -> dict[str, Any]:
        """GET with retry-on-transient.

        Mirrors ``_post_with_retries`` but for GET requests (no body).
        Non-retryable HTTP errors (4xx) and exhausted retries propagate
        as typed exceptions that the caller can classify.
        """
        import asyncio

        last_exc: Exception | None = None
        for attempt in range(1, self._max_attempts + 1):
            try:
                client = self._get_client()
                response = await client.get(f"{self.BASE_URL}{endpoint}")
                if (
                    response.status_code in RETRYABLE_STATUS
                    and attempt < self._max_attempts
                ):
                    await asyncio.sleep(2 ** (attempt - 1))
                    continue
                response.raise_for_status()
                body = response.json()
                if not isinstance(body, dict):
                    raise TypeError(
                        "DataForSEO returned a non-object JSON response"
                    )
                return body
            except httpx.TimeoutException as exc:
                last_exc = exc
                if attempt < self._max_attempts:
                    await asyncio.sleep(2 ** (attempt - 1))
                    continue
                raise SerpProviderTimeout(
                    f"DataForSEO timeout: {exc}"
                ) from exc
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < self._max_attempts:
                    await asyncio.sleep(2 ** (attempt - 1))
                    continue
                raise SerpProviderTimeout(
                    f"DataForSEO connection error: {exc}"
                ) from exc
            except httpx.HTTPStatusError as exc:
                status_code = (
                    exc.response.status_code if exc.response else 0
                )
                detail = ""
                if exc.response is not None:
                    try:
                        err_body = exc.response.json()
                        if isinstance(err_body, dict):
                            msg = err_body.get("status_message", "")
                            if msg:
                                detail = f": {msg}"
                    except Exception:  # noqa: BLE001
                        detail = ""
                if (
                    status_code in RETRYABLE_STATUS
                    and attempt < self._max_attempts
                ):
                    await asyncio.sleep(2 ** (attempt - 1))
                    continue
                if 500 <= status_code < 600:
                    raise SerpProvider5xx(
                        f"DataForSEO HTTP {status_code}{detail}"
                    ) from exc
                raise SerpProvider4xx(
                    f"DataForSEO HTTP {status_code}{detail}"
                ) from exc
        if last_exc is not None:
            raise SerpProviderTimeout(str(last_exc)) from last_exc
        raise SerpProvider5xx("DataForSEO request exhausted retries")


# ── Module-level singleton ──────────────────────────────────
# Mirrors the pattern used by backlink_analysis.service so that
# the connection pool is created once and reused across requests.

_client: SERPDataForSEOClient | None = None
_credentials: tuple[str, str] | None = None


import base64

async def get_serp_client() -> SERPDataForSEOClient:
    """Return the shared SERPDataForSEOClient singleton.

    The singleton is recreated only when the credentials change,
    so a credential rotation mid-process is handled correctly.
    """
    global _client, _credentials

    encoded_credentials = settings.BASE64_DATAFORSEO_Format

    if not encoded_credentials:
        raise SERPDataForSEOConfigurationError(
            "DataForSEO Base64 credentials are not configured"
        )

    try:
        decoded_credentials = base64.b64decode(
            encoded_credentials,
            validate=True
        ).decode("utf-8")

        login, password = decoded_credentials.split(":", 1)

        if not login or not password:
            raise ValueError("Login or password is empty")

    except (ValueError, UnicodeDecodeError) as exc:
        raise SERPDataForSEOConfigurationError(
            "Invalid DataForSEO Base64 credentials"
        ) from exc

    credentials = (login, password)

    if _credentials != credentials:
        if _client is not None:
            await _client.aclose()

        _client = SERPDataForSEOClient(
            login,
            password,
            timeout=settings.SERP_PROVIDER_TIMEOUT,
            max_attempts=3,
        )

        _credentials = credentials

    return _client

# async def get_serp_client() -> SERPDataForSEOClient:
#     """Return the shared SERPDataForSEOClient singleton.

#     The singleton is recreated only when the credentials change,
#     so a credential rotation mid-process is handled correctly.
#     """
#     global _client, _credentials
#     if not settings.DATAFORSEO_LOGIN or not settings.DATAFORSEO_PASSWORD:
#         raise SERPDataForSEOConfigurationError(
#             "DataForSEO credentials are not configured"
#         )
#     credentials = (settings.DATAFORSEO_LOGIN, settings.DATAFORSEO_PASSWORD)
#     if _credentials != credentials:
#         if _client is not None:
#             await _client.aclose()
#         _client = SERPDataForSEOClient(
#             settings.DATAFORSEO_LOGIN,
#             settings.DATAFORSEO_PASSWORD,
#             timeout=settings.SERP_PROVIDER_TIMEOUT,
#             max_attempts=3,
#         )
#         _credentials = credentials
#     return _client


async def close_serp_client() -> None:
    """Close the shared client (call during app shutdown)."""
    global _client, _credentials
    if _client is not None:
        await _client.aclose()
    _client = None
    _credentials = None
