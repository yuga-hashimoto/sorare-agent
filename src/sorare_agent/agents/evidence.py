"""Evidence agent: fetch same-season secondary sales & floor with fetch-time TTL and budget."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sorare_agent.config import AgentConfig
from sorare_agent.models import MarketListing, Rarity, SaleRecord, utc_now
from sorare_agent.services.market_evidence import fetch_group_floor, fetch_group_sales
from sorare_agent.storage.db import Database


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _fresh(ts: str | None, overall: str | None, cutoff: datetime) -> bool:
    ts = ts or overall
    if not ts:
        return False
    try:
        parsed = datetime.fromisoformat(str(ts))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed >= cutoff


@dataclass
class EvidenceResult:
    evidence: dict[tuple[str, Rarity, bool], dict[str, Any]] = field(default_factory=dict)
    requests_used: int = 0
    errors: list[dict[str, Any]] = field(default_factory=list)


class EvidenceAgent:
    name = "evidence"

    def __init__(self, config: AgentConfig, db: Database) -> None:
        self.config = config
        self.db = db

    async def run(
        self,
        client: Any,
        *,
        groups: dict[tuple[str, Rarity, bool], list[MarketListing]],
        rates: dict[str, Any],
        request_budget: int | None = None,
        now: datetime | None = None,
    ) -> EvidenceResult:
        ref = _aware(now or utc_now())
        budget = self.config.scan_request_budget if request_budget is None else request_budget
        cutoff = ref - timedelta(hours=self.config.effective_max_evidence_age_hours)
        result = EvidenceResult()
        for player_slug, rarity, in_season in groups:
            state = self.db.get_market_fetch_state(player_slug, rarity, in_season)
            sales_fresh = _fresh(state.get("sales_fetched_at"), state.get("fetched_at"), cutoff)
            floor_fresh = _fresh(state.get("floor_fetched_at"), state.get("fetched_at"), cutoff)
            if not sales_fresh and result.requests_used < budget:
                result.requests_used += 1
                try:
                    result.errors.extend(
                        await fetch_group_sales(
                            client,
                            self.db,
                            player_slug=player_slug,
                            rarity=rarity,
                            in_season=in_season,
                            rates=rates,
                            lookback_days=self.config.scan_sales_lookback_days,
                            now=ref,
                        )
                    )
                except Exception as exc:  # noqa: BLE001 - one group failure must not abort evidence
                    result.errors.append({"player_slug": player_slug, "error": str(exc)})
            if not floor_fresh and result.requests_used < budget:
                result.requests_used += 1
                try:
                    await fetch_group_floor(
                        client,
                        self.db,
                        player_slug=player_slug,
                        rarity=rarity,
                        in_season=in_season,
                        rates=rates,
                        now=ref,
                    )
                except Exception as exc:  # noqa: BLE001 - one group failure must not abort evidence
                    result.errors.append({"player_slug": player_slug, "error": str(exc)})
            state = self.db.get_market_fetch_state(player_slug, rarity, in_season)
            sales_ok = _fresh(state.get("sales_fetched_at"), state.get("fetched_at"), cutoff)
            floor_ok = _fresh(state.get("floor_fetched_at"), state.get("fetched_at"), cutoff)
            sales: list[SaleRecord] = []
            if sales_ok:
                sales = self.db.get_recent_sales(
                    player_slug, rarity, in_season, days=self.config.scan_sales_lookback_days
                )
            floor_value: float | None = None
            if floor_ok:
                floor_obs = self.db.get_latest_floor_observation(
                    player_slug, rarity, in_season, floor_only=True
                )
                if floor_obs is not None:
                    floor_value = float(floor_obs["floor_price_eur"])
            result.evidence[(player_slug, rarity, in_season)] = {
                "sales": sales,
                "floor": floor_value,
            }
        return result
