"""Scout agent: incremental updatedAfter paging of live single-sale offers."""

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
    resume_cursor: str | None = None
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
        resuming = bool(state.get("resume_cursor") and state.get("resume_updated_after"))
        if resuming:
            cursor: str | None = str(state["resume_cursor"])
            updated_after = str(state["resume_updated_after"])
        else:
            cursor = None
            if state.get("last_scan_at"):
                updated_after = str(state["last_scan_at"])
            else:
                updated_after = (
                    ref - timedelta(minutes=self.config.scout_first_lookback_minutes)
                ).isoformat()
        result.updated_after = updated_after
        page_size = self.config.scan_page_size
        offer_page_size = getattr(client, "offer_page_size", None)
        if callable(offer_page_size):
            try:
                page_size = int(offer_page_size(min(page_size, max(1, limit))))
            except (TypeError, ValueError):
                page_size = min(page_size, max(1, limit))
        has_next = False
        end_cursor: str | None = None
        for _ in range(self.config.scan_max_pages):
            variables: dict[str, Any] = {
                "first": max(1, page_size),
                "sport": self.config.sport,
                "updatedAfter": updated_after,
            }
            if cursor is not None:
                variables["after"] = cursor
            data = await client.execute(LIVE_SINGLE_SALE_OFFERS_QUERY, variables)
            result.pages += 1
            page = (data.get("tokens") or {}).get("liveSingleSaleOffers") or {}
            for node in page.get("nodes") or []:
                listing, err = parse_offer_node(
                    node, rarity=rarity, rates=rates, observed_at=ref
                )
                if err:
                    result.errors.append({"listing_id": node.get("id"), "error": err})
                    continue
                if listing is None:
                    continue
                self.db.record_listing(listing)
                result.listings.append(listing)
                result.scanned_limited += 1
                if limit > 0 and result.scanned_limited >= limit:
                    break
            page_info = page.get("pageInfo") or {}
            has_next = bool(page_info.get("hasNextPage"))
            end_cursor = str(page_info["endCursor"]) if page_info.get("endCursor") else None
            if not has_next or not end_cursor or (limit > 0 and result.scanned_limited >= limit):
                break
            cursor = end_cursor

        if has_next and end_cursor:
            result.coverage_partial = True
            result.resume_cursor = end_cursor
            self.db.save_scan_state(
                last_scan_at=state.get("last_scan_at"),
                resume_cursor=end_cursor,
                resume_updated_after=updated_after,
                coverage_partial=True,
            )
        else:
            result.coverage_partial = False
            result.resume_cursor = None
            result.last_scan_at = ref.isoformat()
            self.db.save_scan_state(
                last_scan_at=ref.isoformat(),
                resume_cursor=None,
                resume_updated_after=None,
                coverage_partial=False,
            )
        return result
