"""Deterministic evidence-based valuation & expected value (EV) engine.

Exit value is conservatively anchored to the minimum of:
- recency-weighted secondary median (SINGLE_SALE_OFFER evidence only), and
- best competing floor excluding the listing itself, with a small undercut.

News/catalyst adjustments are clamped and can never turn a rejected listing into a buy.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from sorare_agent.config import AgentConfig
from sorare_agent.models import (
    MarketListing,
    NewsSignal,
    SaleRecord,
    TradeAction,
    TradeIntent,
    ValuationResult,
    utc_now,
)

# Bound LLM news adjustment strictly so hallucinations cannot inflate fair value arbitrarily
MAX_NEWS_ADJUSTMENT_PCT = 0.20


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def weighted_median(points: list[tuple[float, float]]) -> float:
    """Weighted median of (value, weight) pairs."""
    valid = [(float(v), max(0.0, float(w))) for v, w in points if float(v) > 0]
    if not valid:
        return 0.0
    valid.sort(key=lambda item: item[0])
    total = sum(w for _, w in valid)
    if total <= 0:
        values = sorted(v for v, _ in valid)
        mid = len(values) // 2
        return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2.0
    cumulative = 0.0
    half = total / 2.0
    for idx, (value, weight) in enumerate(valid):
        cumulative += weight
        if abs(cumulative - half) <= 1e-12 and idx + 1 < len(valid):
            return (value + valid[idx + 1][0]) / 2.0
        if cumulative > half or abs(cumulative - half) <= 1e-12:
            return value
    return valid[-1][0]


def recency_weighted_sales_median(
    sales: list[SaleRecord],
    *,
    half_life_days: float,
    now: datetime | None = None,
) -> float:
    ref = _aware(now or utc_now())
    half_life_hours = max(half_life_days * 24.0, 1e-6)
    points: list[tuple[float, float]] = []
    for sale in sales:
        if sale.price_eur <= 0:
            continue
        age_hours = max(0.0, (ref - _aware(sale.sold_at)).total_seconds() / 3600.0)
        weight = 0.5 ** (age_hours / half_life_hours)
        points.append((sale.price_eur, weight))
    return weighted_median(points)


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = pct * (len(sorted_values) - 1)
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    frac = rank - low
    return sorted_values[low] * (1.0 - frac) + sorted_values[high] * frac


def sales_dispersion_ratio(sales: list[SaleRecord]) -> float:
    """Robust IQR/median dispersion measure; 0 for fewer than two sales."""
    prices = sorted(s.price_eur for s in sales if s.price_eur > 0)
    if len(prices) < 2:
        return 0.0
    median = _percentile(prices, 0.50)
    if median <= 0:
        return 0.0
    iqr = _percentile(prices, 0.75) - _percentile(prices, 0.25)
    return iqr / median


def _falling_trend(sales: list[SaleRecord], threshold_ratio: float) -> bool:
    ordered = sorted((s for s in sales if s.price_eur > 0), key=lambda s: _aware(s.sold_at))
    if len(ordered) < 3:
        return False
    half = max(1, len(ordered) // 2)
    older = [s.price_eur for s in ordered[:half]]
    recent = [s.price_eur for s in ordered[-half:]]
    older_median = weighted_median([(p, 1.0) for p in older])
    recent_median = weighted_median([(p, 1.0) for p in recent])
    return older_median > 0 and recent_median < older_median * threshold_ratio


def _compute_costs_and_profit(
    *,
    base_exit_value: float,
    news_pct: float,
    listing: MarketListing,
    sales_count: int,
    config: AgentConfig,
    fee_bps: int,
    spread_bps: int,
) -> dict[str, float]:
    news_adj_eur = round(base_exit_value * news_pct, 4)
    fair_value = max(0.01, round(base_exit_value + news_adj_eur, 4))
    if sales_count <= 0:
        estimated_days = 30.0
        liquidity_score = 0.0
    else:
        estimated_days = min(30.0, max(1.0, 30.0 / sales_count))
        liquidity_score = min(1.0, sales_count / 15.0)
    illiquidity_pct = config.base_slippage_pct + config.max_extra_slippage_pct * (1.0 - liquidity_score)
    fee_eur = round(fair_value * (fee_bps / 10_000.0), 4)
    fx_spread_eur = round(listing.ask_price_eur * (spread_bps / 10_000.0), 4)
    slippage_eur = round(fair_value * illiquidity_pct, 4)
    net_exit = fair_value - fee_eur - slippage_eur
    profit = round(net_exit - listing.ask_price_eur - fx_spread_eur, 4)
    roi = round(profit / listing.ask_price_eur, 4) if listing.ask_price_eur > 0 else -1.0
    return {
        "news_adjustment_eur": news_adj_eur,
        "fair_value_eur": fair_value,
        "fee_eur": fee_eur,
        "fx_spread_eur": fx_spread_eur,
        "liquidity_discount_eur": slippage_eur,
        "net_expected_profit_eur": profit,
        "expected_roi": roi,
        "estimated_days_to_sell": round(estimated_days, 2),
        "liquidity_score": round(liquidity_score, 3),
    }


def evaluate_listing(
    listing: MarketListing,
    recent_sales: list[SaleRecord],
    config: AgentConfig,
    signals: list[NewsSignal] | None = None,
    *,
    market_fee_bps: int | None = None,
    fx_spread_bps: int | None = None,
    competing_floor_eur: float | None = None,
    require_competing_floor: bool = False,
    now: datetime | None = None,
) -> ValuationResult:
    """Compute conservative net expected profit and evidence rejection criteria."""
    fee_bps = config.market_fee_bps if market_fee_bps is None else market_fee_bps
    spread_bps = config.fx_spread_bps if fx_spread_bps is None else fx_spread_bps
    ref = _aware(now or utc_now())

    sales = [s for s in recent_sales if s.price_eur > 0]
    sales_count = len(sales)
    weighted_median_sale = recency_weighted_sales_median(
        sales, half_life_days=config.recency_half_life_days, now=ref
    )
    median_sale = weighted_median_sale if weighted_median_sale > 0 else listing.floor_price_eur

    self_floor = (
        listing.floor_listing_id is not None
        and listing.floor_listing_id == listing.listing_id
    )
    own_floor = self_floor and competing_floor_eur is None
    if own_floor:
        rival_floor: float | None = None
        competing_floor = 0.0
        base_exit_value = median_sale if weighted_median_sale > 0 else listing.floor_price_eur
    else:
        rival_floor = competing_floor_eur if competing_floor_eur is not None else listing.floor_price_eur
        if rival_floor <= 0:
            rival_floor = listing.floor_price_eur
        competing_floor = round(max(0.01, rival_floor * (1.0 - config.floor_undercut_pct)), 4)
        base_exit_value = (
            min(median_sale, competing_floor) if weighted_median_sale > 0 else competing_floor
        )
    base_exit_value = max(0.01, base_exit_value)

    raw_news_pct = 0.0
    for sig in signals or []:
        raw_news_pct += sig.price_impact_pct * sig.confidence
    clamped_news_pct = max(-MAX_NEWS_ADJUSTMENT_PCT, min(MAX_NEWS_ADJUSTMENT_PCT, raw_news_pct))

    base_costs = _compute_costs_and_profit(
        base_exit_value=base_exit_value,
        news_pct=0.0,
        listing=listing,
        sales_count=sales_count,
        config=config,
        fee_bps=fee_bps,
        spread_bps=spread_bps,
    )
    costs = _compute_costs_and_profit(
        base_exit_value=base_exit_value,
        news_pct=clamped_news_pct,
        listing=listing,
        sales_count=sales_count,
        config=config,
        fee_bps=fee_bps,
        spread_bps=spread_bps,
    )

    if self_floor and rival_floor is not None:
        floor_for_checks = float(rival_floor)
    elif own_floor and rival_floor is None:
        floor_for_checks = median_sale
    else:
        floor_for_checks = listing.floor_price_eur
    floor_to_median = floor_for_checks / median_sale if median_sale > 0 else 1.0
    evidence_rejections: list[str] = []
    if own_floor and require_competing_floor:
        evidence_rejections.append(
            "Own-floor listing: no competing same-season Limited rival floor could be determined"
        )
    if sales_count < config.min_recent_sales_30d:
        evidence_rejections.append(
            f"Low liquidity: {sales_count} sales in 30d < min {config.min_recent_sales_30d}"
        )
    if costs["estimated_days_to_sell"] > config.max_estimated_days_to_sell:
        evidence_rejections.append(
            f"Slow turnover: est. {costs['estimated_days_to_sell']:.1f}d to sell "
            f"> max {config.max_estimated_days_to_sell:.1f}d"
        )
    if sales:
        latest_age_days = max(0.0, (ref - max(_aware(s.sold_at) for s in sales)).total_seconds() / 86400.0)
        if latest_age_days > config.max_sale_age_days:
            evidence_rejections.append(
                f"Stale data: latest secondary sale is {latest_age_days:.1f}d old "
                f"> max {config.max_sale_age_days:.1f}d"
            )
    else:
        evidence_rejections.append("Stale data: no secondary sales in evidence window")
    if _falling_trend(sales, config.falling_trend_ratio):
        evidence_rejections.append("Falling trend: recent secondary median is below older median")
    dispersion = sales_dispersion_ratio(sales)
    if dispersion > config.max_sales_dispersion_ratio:
        evidence_rejections.append(
            f"Wide dispersion: IQR/median {dispersion:.0%} > max {config.max_sales_dispersion_ratio:.0%}"
        )
    if listing.ask_price_eur > floor_for_checks * 1.05:
        evidence_rejections.append(
            f"Ask €{listing.ask_price_eur:.2f} exceeds 105% of current floor €{floor_for_checks:.2f}"
        )
    if floor_to_median < 0.70:
        evidence_rejections.append(
            f"Falling-knife warning: floor €{floor_for_checks:.2f} is "
            f"{floor_to_median:.0%} of median €{median_sale:.2f}"
        )

    def _threshold_reasons(c: dict[str, float]) -> list[str]:
        reasons: list[str] = []
        if c["net_expected_profit_eur"] < config.min_net_profit_eur:
            reasons.append(
                f"Net expected profit €{c['net_expected_profit_eur']:.2f} "
                f"< threshold €{config.min_net_profit_eur:.2f}"
            )
        if c["expected_roi"] < config.min_expected_roi:
            reasons.append(
                f"Expected ROI {c['expected_roi']:.1%} < threshold {config.min_expected_roi:.1%}"
            )
        return reasons

    base_rejections = evidence_rejections + _threshold_reasons(base_costs)
    rejections = evidence_rejections + _threshold_reasons(costs)
    if clamped_news_pct > 0 and base_rejections:
        rejections.append(
            "News adjustment cannot turn an evidence/profit rejection into a buy on its own"
        )

    return ValuationResult(
        card_slug=listing.card_slug,
        player_slug=listing.player_slug,
        ask_price_eur=round(listing.ask_price_eur, 4),
        fair_value_eur=costs["fair_value_eur"],
        median_sale_eur=round(median_sale, 4),
        floor_price_eur=round(listing.floor_price_eur, 4),
        news_adjustment_eur=costs["news_adjustment_eur"],
        fee_eur=costs["fee_eur"],
        fx_spread_eur=costs["fx_spread_eur"],
        liquidity_discount_eur=costs["liquidity_discount_eur"],
        net_expected_profit_eur=costs["net_expected_profit_eur"],
        expected_roi=costs["expected_roi"],
        recent_sales_30d=sales_count,
        estimated_days_to_sell=costs["estimated_days_to_sell"],
        liquidity_score=costs["liquidity_score"],
        competing_floor_eur=competing_floor,
        passed=len(rejections) == 0,
        rejection_reasons=rejections,
    )


def build_buy_intent(
    listing: MarketListing,
    valuation: ValuationResult,
    rationale: str,
    *,
    strategy: Literal["taker", "maker"] = "taker",
) -> TradeIntent:
    """Build a structured TradeIntent JSON from a passing valuation."""
    action = TradeAction.BUY_OFFER if listing.listing_type == "single_sale_offer" else TradeAction.BID_AUCTION
    return TradeIntent(
        action=action,
        strategy=strategy,
        card_slug=listing.card_slug,
        asset_id=listing.asset_id,
        player_slug=listing.player_slug,
        club_slug=listing.club_slug,
        league_slug=listing.league_slug,
        rarity=listing.rarity,
        price_eur=listing.ask_price_eur,
        currency=listing.currency,
        in_season=listing.in_season,
        market_median_eur=valuation.median_sale_eur,
        market_floor_eur=valuation.floor_price_eur,
        expected_profit_eur=valuation.net_expected_profit_eur,
        expected_roi=valuation.expected_roi,
        fee_eur=valuation.fee_eur,
        offer_id=listing.listing_id if action == TradeAction.BUY_OFFER else None,
        auction_id=listing.listing_id if action == TradeAction.BID_AUCTION else None,
        reason=rationale,
    )


def valuation_summary_fields(valuation: ValuationResult) -> dict[str, Any]:
    return {
        "fair_value_eur": valuation.fair_value_eur,
        "median_sale_eur": valuation.median_sale_eur,
        "competing_floor_eur": valuation.competing_floor_eur,
        "net_expected_profit_eur": valuation.net_expected_profit_eur,
        "expected_roi": valuation.expected_roi,
    }
