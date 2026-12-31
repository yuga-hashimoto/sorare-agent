"""Scout agent: newest-first updatedAfter paging of live single-sale offers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sorare_agent.api.queries import LIVE_SINGLE_SALE_OFFERS_QUERY
from sorare_agent.config import AgentConfig
from sorare_agent.models import MarketListing, Rarity, utc_now
from sorare_agent.services.market_evidence import parse_offer_node
from sorare_agent.services.sync import fetch_market_parameters
from sorare_agent.storage.db import Database


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _parse_timestamp(raw: Any) -> datetime | None:
    if raw is None:
        return None
    text = raw.strip() if isinstance(raw, str) else str(raw).strip()
    if not text:
        return None
    try:
        return _aware(datetime.fromisoformat(text))
    except (TypeError, ValueError):
        return None


@dataclass
class ScoutResult:
    listings: list[MarketListing] = field(default_factory=list)
    rates: dict[str, Any] = field(default_factory=dict)
    live_fee_bps: int | None = None
    errors: list[dict[str, Any]] = field(default_factory=list)
    scanned_limited: int = 0
    pages: int = 0
    updated_after: str | None = None
    coverage_partial: bool = False
    last_scan_at: str | None = None

    def groups(self) -> dict[tuple[str, Rarity, bool], list[MarketListing]]:
        grouped: dict[tuple[str, Rarity, bool], list[MarketListing]] = {}
        for listing in self.listings:
            key = (listing.player_slug, listing.rarity, bool(listing.in_season))
            grouped.setdefault(key, []).append(listing)
        return grouped


class ScoutAgent:
    name = "scout"

    def __init__(self, config: AgentConfig, db: Database) -> None:
        self.config = config
        self.db = db

    async def run(
        self,
        client: Any,
        *,
        limit: int = 20,
        now: datetime | None = None,
    ) -> ScoutResult:
        ref = _aware(now or utc_now())
        rarity = Rarity(self.config.rarity)
        rates, live_fee_bps = await fetch_market_parameters(client)
        if live_fee_bps is not None:
            self.db.set_market_fee_bps(live_fee_bps)
        result = ScoutResult(rates=rates, live_fee_bps=live_fee_bps)
        state = self.db.get_scan_state()
        lookback = ref - timedelta(minutes=self.config.scout_first_lookback_minutes)
        stored_last_scan = state.get("last_scan_at")
        stored_dt = _parse_timestamp(stored_last_scan)
        if stored_dt is not None and stored_dt >= lookback:
            updated_after = (
                stored_last_scan.strip()
                if isinstance(stored_last_scan, str)
                else stored_dt.isoformat()
            )
        else:
            updated_after = lookback.isoformat()
        result.updated_after = updated_after
        page_size = self.config.scan_page_size
        offer_page_size = getattr(client, "offer_page_size", None)
        if callable(offer_page_size):
            try:
                page_size = int(offer_page_size(min(page_size, max(1, limit))))
            except (TypeError, ValueError):
                page_size = min(page_size, max(1, limit))
        seen_ids: set[str] = set()
        partial = False
        cursor: str | None = None
        max_pages = self.config.scan_max_pages
        for page_index in range(max_pages):
            variables: dict[str, Any] = {
                "last": max(1, page_size),
                "sport": self.config.sport,
                "updatedAfter": updated_after,
            }
            if cursor is not None:
                variables["before"] = cursor
            data = await client.execute(LIVE_SINGLE_SALE_OFFERS_QUERY, variables)
            result.pages += 1
            page = (data.get("tokens") or {}).get("liveSingleSaleOffers") or {}
            nodes = list(page.get("nodes") or [])
            page_info = page.get("pageInfo") or {}
            has_previous = bool(page_info.get("hasPreviousPage"))
            start_cursor = (
                str(page_info["startCursor"]) if page_info.get("startCursor") else None
            )
            limit_reached = False
            # Nodes arrive in ascending order; walk newest to oldest.
            for node_index in range(len(nodes) - 1, -1, -1):
                node = nodes[node_index]
                listing, err = parse_offer_node(
                    node, rarity=rarity, rates=rates, observed_at=ref
                )
                if err:
                    result.errors.append({"listing_id": node.get("id"), "error": err})
                    continue
                if listing is None:
                    continue
                if listing.listing_id in seen_ids:
                    continue
                seen_ids.add(listing.listing_id)
                self.db.record_listing(listing)
                result.listings.append(listing)
                result.scanned_limited += 1
                if limit > 0 and result.scanned_limited >= limit:
                    # Any older node still on this page was left unread.
                    if node_index > 0:
                        partial = True
                    limit_reached = True
                    break
            if limit_reached:
                if has_previous:
                    partial = True
                break
            if not has_previous:
                break
            if start_cursor is None:
                partial = True
                break
            if page_index + 1 >= max_pages:
                partial = True
                break
            cursor = start_cursor

        result.coverage_partial = partial
        result.last_scan_at = ref.isoformat()
        self.db.save_scan_state(
            last_scan_at=ref.isoformat(),
            resume_cursor=None,
            resume_updated_after=None,
            coverage_partial=partial,
        )
        return result
