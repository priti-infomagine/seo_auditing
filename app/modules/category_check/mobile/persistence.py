"""
PageResultStore — idempotent persistence of per-page mobile rule results.

Upserts are keyed by (audit_id, page_id, rule_id). Since page results are
stored in the Redis ``mobile:audit:{audit_id}:pages`` hash keyed by URL,
re-running a page simply overwrites the same hash field — which is
idempotent at the page level. Rule-level results within are replaced
wholesale, so re-running with the same data yields identical state.
"""
from __future__ import annotations

from typing import Any

from .events import MobileEventBus


class PageResultStore:
    """Stores per-page mobile rule results idempotently."""

    async def upsert(
        self,
        audit_id: str,
        page_id: str,
        page_result: dict[str, Any],
    ) -> None:
        """Upsert a page's full rule-result set.

        Idempotent: same (audit_id, page_id) overwrites the previous value.
        """
        url = page_result.get("url", page_id)
        MobileEventBus.set_page_state(audit_id, url, dict(page_result))

    async def get(self, audit_id: str, page_id: str) -> dict[str, Any] | None:
        from .events import MobileEventBus as _Bus

        url = page_id.split(":", 1)[-1] if ":" in page_id else page_id
        state = _Bus.get_page_state(audit_id, url)
        return state or None

    async def get_all_for_audit(self, audit_id: str) -> list[dict[str, Any]]:
        states = MobileEventBus.get_all_page_states(audit_id)
        return list(states.values())


__all__ = ["PageResultStore"]
