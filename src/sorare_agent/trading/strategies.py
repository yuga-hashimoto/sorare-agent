"""Taker and maker strategies behind one typed interface."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, cast

from sorare_agent.config import AgentConfig
from sorare_agent.models import (
    MarketListing,
    NewsSignal,
    Rarity,
    SaleRecord,
    TradeAction,
    TradeIntent,
    ValuationResult,
)
from sorare_agent.trading.valuation import (
    build_buy_intent,
    evaluate_listing,
    recency_weighted_sales_median,
)


@dataclass(frozen=True)
class StrategyEvaluation:
    strategy: str
    valuation: ValuationResult
    intent: TradeIntent | None


class TradingStrategy(Protocol):
    """Common interface for deterministic entry strategies."""

    name: str

    def evaluate(self, **kwargs: Any) -> StrategyEvaluation: ...


class TakerStrategy:
    name = "taker"

    def evaluate(
        self,
        *,
        listing: MarketListing,
        recent_sales: list[SaleRecord],
        config: AgentConfig,
        signals: list[NewsSignal] | None = None,
        market_fee_bps: int | None = None,
        competing_floor_eur: float | None = None,
        require_competing_floor: bool = False,
    ) -> StrategyEvaluation:
        valuation = evaluate_listing(
            listing,
            recent_sales,
            config,
            signals,
            market_fee_bps=market_fee_bps,
            competing_floor_eur=competing_floor_eur,
            require_competing_floor=require_competing_floor,
        )
        intent = None
        if valuation.passed:
            intent = build_buy_intent(
                listing,
                valuation,
                rationale=(
                    f"Taker edge (net +€{valuation.net_expected_profit_eur:.2f}, "
                    f"ROI {valuation.expected_roi:.1%})"
                ),
                strategy="taker",
            )
        return StrategyEvaluation(strategy=self.name, valuation=valuation, intent=intent)


class MakerStrategy:
    """Paper-only passive bid below trailing sale median, resold by listing."""

    name = "maker"

    def evaluate(
        self,
        *,
        player_slug: str,
        rarity: Rarity,
        in_season: bool,
        recent_sales: list[SaleRecord],
        config: AgentConfig,
        signals: list[NewsSignal] | None = None,
        market_fee_bps: int | None = None,
        competing_floor_eur: float | None = None,
        card_slug: str | None = None,
        asset_id: str = "",
        club_slug: str = "unknown",
        league_slug: str = "unknown",
    ) -> StrategyEvaluation:
        fee_bps = config.market_fee_bps if market_fee_bps is None else market_fee_bps
        median = recency_weighted_sales_median(
            recent_sales, half_life_days=config.recency_half_life_days
        )
        if median <= 0:
            median = competing_floor_eur or 0.01
        rival_floor = competing_floor_eur if competing_floor_eur is not None else median
        ratio_bid = max(0.01, round(median * config.maker_bid_ratio_to_median, 4))
        exit_anchor = min(median, max(0.01, rival_floor * (1.0 - config.floor_undercut_pct)))
        sales_count = len([s for s in recent_sales if s.price_eur > 0])
        liquidity_score = min(1.0, sales_count / 15.0)
        slip_pct = config.base_slippage_pct + config.max_extra_slippage_pct * (1.0 - liquidity_score)
        fee_rate = fee_bps / 10_000.0
        spread_rate = config.fx_spread_bps / 10_000.0
        max_bid_profit = exit_anchor * (1.0 - fee_rate - slip_pct) - config.min_net_profit_eur
        max_bid_roi = (
            exit_anchor * (1.0 - fee_rate - slip_pct)
            / (1.0 + config.min_expected_roi)
            / (1.0 + spread_rate)
        )
        bid_price = round(max(0.01, min(ratio_bid, max_bid_profit, max_bid_roi)), 4)
        slug = card_slug or f"maker-{player_slug}-{rarity.value}-{int(in_season)}"
        listing = MarketListing(
            listing_id=f"maker-bid:{player_slug}",
            listing_type="auction",
            card_slug=slug,
            asset_id=asset_id,
            player_slug=player_slug,
            player_name=player_slug,
            club_slug=club_slug,
            league_slug=league_slug,
            rarity=rarity,
            in_season=in_season,
            ask_price_eur=bid_price,
            floor_price_eur=max(0.01, rival_floor),
        )
        valuation = evaluate_listing(
            listing,
            recent_sales,
            config,
            signals,
            market_fee_bps=market_fee_bps,
            competing_floor_eur=competing_floor_eur,
        )
        intent = None
        if valuation.passed:
            intent = TradeIntent(
                action=TradeAction.BID_AUCTION,
                strategy="maker",
                card_slug=slug,
                asset_id=asset_id,
                player_slug=player_slug,
                club_slug=club_slug,
                league_slug=league_slug,
                rarity=rarity,
                price_eur=bid_price,
                in_season=in_season,
                market_median_eur=round(median, 4),
                market_floor_eur=round(max(0.01, rival_floor), 4),
                expected_profit_eur=valuation.net_expected_profit_eur,
                expected_roi=valuation.expected_roi,
                fee_eur=valuation.fee_eur,
                auction_id=None,
                reason=(
                    f"Maker paper bid below trailing median €{median:.2f} "
                    f"(expected net +€{valuation.net_expected_profit_eur:.2f}, ROI {valuation.expected_roi:.1%})"
                ),
            )
        return StrategyEvaluation(strategy=self.name, valuation=valuation, intent=intent)


_STRATEGIES: dict[str, TakerStrategy | MakerStrategy] = {
    "taker": TakerStrategy(),
    "maker": MakerStrategy(),
}


def get_strategy(name: str) -> TradingStrategy:
    key = name.strip().lower()
    if key not in _STRATEGIES:
        raise ValueError(f"Unknown strategy '{name}' (expected one of {sorted(_STRATEGIES)})")
    return cast(TradingStrategy, _STRATEGIES[key])


def evaluate_taker(
    listing: MarketListing,
    recent_sales: list[SaleRecord],
    config: AgentConfig,
    signals: list[NewsSignal] | None = None,
    *,
    market_fee_bps: int | None = None,
    competing_floor_eur: float | None = None,
    require_competing_floor: bool = False,
) -> StrategyEvaluation:
    return TakerStrategy().evaluate(
        listing=listing,
        recent_sales=recent_sales,
        config=config,
        signals=signals,
        market_fee_bps=market_fee_bps,
        competing_floor_eur=competing_floor_eur,
        require_competing_floor=require_competing_floor,
    )


def evaluate_maker(
    *,
    player_slug: str,
    rarity: Rarity,
    in_season: bool,
    recent_sales: list[SaleRecord],
    config: AgentConfig,
    signals: list[NewsSignal] | None = None,
    market_fee_bps: int | None = None,
    competing_floor_eur: float | None = None,
    card_slug: str | None = None,
    asset_id: str = "",
    club_slug: str = "unknown",
    league_slug: str = "unknown",
) -> StrategyEvaluation:
    return MakerStrategy().evaluate(
        player_slug=player_slug,
        rarity=rarity,
        in_season=in_season,
        recent_sales=recent_sales,
        config=config,
        signals=signals,
        market_fee_bps=market_fee_bps,
        competing_floor_eur=competing_floor_eur,
        card_slug=card_slug,
        asset_id=asset_id,
        club_slug=club_slug,
        league_slug=league_slug,
    )
