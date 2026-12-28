"""Valuation agent: deterministic taker/maker evaluation over fresh evidence."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sorare_agent.config import AgentConfig
from sorare_agent.models import MarketListing, Rarity, TradeIntent, utc_now
from sorare_agent.services.market_evidence import fetch_rival_floor
from sorare_agent.storage.db import Database
from sorare_agent.trading.strategies import evaluate_maker, evaluate_taker


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class ValuationAgent:
    name = "valuation"

    def __init__(self, config: AgentConfig, db: Database) -> None:
        self.config = config
        self.db = db

    async def run(
        self,
        *,
        groups: dict[tuple[str, Rarity, bool], list[MarketListing]],
        evidence: dict[tuple[str, Rarity, bool], dict[str, Any]],
        strategy: str = "taker",
        live_fee_bps: int | None = None,
        now: datetime | None = None,
        client: Any | None = None,
        rates: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ref = _aware(now or utc_now())
        fee_bps = (
            live_fee_bps
            if live_fee_bps is not None
            else self.db.get_market_fee_bps() or self.config.market_fee_bps
        )
        max_age = self.config.effective_max_evidence_age_hours
        opportunities: list[dict[str, Any]] = []
        intents: list[TradeIntent] = []
        passed = 0
        strategies = ["taker", "maker"] if strategy == "both" else [strategy]

        for key, group_listings in groups.items():
            player_slug, rarity, in_season = key
            group_evidence = evidence.get(key) or {"sales": [], "floor": None}
            sales = list(group_evidence.get("sales") or [])
            floor_value = group_evidence.get("floor")
            floor_obs = self.db.get_latest_floor_observation(
                player_slug, rarity, in_season, floor_only=True
            )
            floor_listing_id = (
                str(floor_obs["listing_id"])
                if floor_obs is not None and floor_obs.get("listing_id")
                else None
            )
            signals = self.db.get_active_signals(player_slug)
            competing_floor = self.db.get_competing_floor(
                player_slug,
                rarity,
                in_season,
                exclude_listing_id=None,
                max_age_hours=max_age,
                now=ref,
            )
            if "maker" in strategies:
                listing = group_listings[0]
                evaluation = evaluate_maker(
                    player_slug=player_slug,
                    rarity=rarity,
                    in_season=in_season,
                    recent_sales=sales,
                    config=self.config,
                    signals=signals,
                    market_fee_bps=fee_bps,
                    competing_floor_eur=competing_floor,
                    card_slug=listing.card_slug,
                    asset_id=listing.asset_id,
                    club_slug=listing.club_slug,
                    league_slug=listing.league_slug,
                )
                opportunities.append(
                    {
                        "listing": listing.model_dump(mode="json"),
                        "strategy": "maker",
                        "valuation": evaluation.valuation.model_dump(mode="json"),
                        "intent": evaluation.intent.model_dump(mode="json")
                        if evaluation.intent is not None
                        else None,
                    }
                )
                if evaluation.valuation.passed and evaluation.intent is not None:
                    passed += 1
                    intents.append(evaluation.intent)
            if "taker" not in strategies:
                continue

            for listing in group_listings:
                listing_competitor = self.db.get_competing_floor(
                    player_slug,
                    rarity,
                    in_season,
                    exclude_listing_id=listing.listing_id,
                    max_age_hours=max_age,
                    now=ref,
                )
                self_floor = (
                    floor_listing_id is not None and floor_listing_id == listing.listing_id
                )
                if listing_competitor is None and not self_floor:
                    listing_competitor = competing_floor
                floor_for_listing = (
                    float(floor_value)
                    if floor_value is not None
                    else float(
                        listing_competitor
                        if listing_competitor is not None
                        else listing.ask_price_eur
                    )
                )
                evaluated = listing.model_copy(
                    update={
                        "floor_price_eur": floor_for_listing,
                        "floor_listing_id": floor_listing_id,
                    }
                )
                evaluation = evaluate_taker(
                    evaluated,
                    sales,
                    self.config,
                    signals,
                    market_fee_bps=fee_bps,
                    competing_floor_eur=listing_competitor,
                )
                if self_floor and listing_competitor is None and evaluation.valuation.passed:
                    rival: float | None = None
                    if client is not None:
                        try:
                            rival = await fetch_rival_floor(
                                client,
                                self.db,
                                self.config,
                                player_slug=player_slug,
                                rarity=rarity,
                                in_season=in_season,
                                rates=rates,
                                exclude_listing_id=listing.listing_id,
                                now=ref,
                            )
                        except Exception:  # noqa: BLE001 - rival lookup failure rejects own-floor candidate
                            rival = None
                    if rival is not None:
                        evaluation = evaluate_taker(
                            evaluated,
                            sales,
                            self.config,
                            signals,
                            market_fee_bps=fee_bps,
                            competing_floor_eur=rival,
                        )
                    else:
                        evaluation = evaluate_taker(
                            evaluated,
                            sales,
                            self.config,
                            signals,
                            market_fee_bps=fee_bps,
                            competing_floor_eur=None,
                            require_competing_floor=True,
                        )
                opportunities.append(
                    {
                        "listing": evaluated.model_dump(mode="json"),
                        "strategy": "taker",
                        "valuation": evaluation.valuation.model_dump(mode="json"),
                        "intent": evaluation.intent.model_dump(mode="json")
                        if evaluation.intent is not None
                        else None,
                    }
                )
                if evaluation.valuation.passed and evaluation.intent is not None:
                    passed += 1
                    intents.append(evaluation.intent)

        return {
            "opportunities": opportunities,
            "intents": intents,
            "passed": passed,
            "evaluated": len(opportunities),
        }
