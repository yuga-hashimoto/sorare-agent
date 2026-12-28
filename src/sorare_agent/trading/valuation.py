"""Deterministic swing-trading valuation & expected value (EV) engine.

Designed for hours-to-weeks swing flips backed by news/context & market inefficiency,
explicitly rejecting thin liquidity, high fee drag, FX spread risk, and floor traps.
"""

from __future__ import annotations

from statistics import median

from sorare_agent.config import AgentConfig
from sorare_agent.models import (
    MarketListing,
    NewsSignal,
    SaleRecord,
    TradeAction,
    TradeIntent,
    ValuationResult,
)

# Bound LLM news adjustment strictly so hallucinations cannot inflate fair value arbitrarily
MAX_NEWS_ADJUSTMENT_PCT = 0.20


def evaluate_listing(
    listing: MarketListing,
    recent_sales: list[SaleRecord],
    config: AgentConfig,
    signals: list[NewsSignal] | None = None,
    *,
    market_fee_bps: int | None = None,
    fx_spread_bps: int | None = None,
) -> ValuationResult:
    """Compute conservative net expected profit and filter criteria deterministically."""
    fee_bps = config.market_fee_bps if market_fee_bps is None else market_fee_bps
    spread_bps = config.fx_spread_bps if fx_spread_bps is None else fx_spread_bps

    sale_prices = [s.price_eur for s in recent_sales if s.price_eur > 0]
    sales_count = len(sale_prices)
    median_sale = float(median(sale_prices)) if sale_prices else listing.floor_price_eur

    # Liquidity score & estimated days to sell based on 30-day turnover
    if sales_count <= 0:
        estimated_days_to_sell = 30.0
        liquidity_score = 0.0
    else:
        estimated_days_to_sell = min(30.0, max(1.0, 30.0 / sales_count))
        liquidity_score = min(1.0, sales_count / 15.0)

    # Conservative anchor blending median sale & current floor
    # If current floor dropped sharply below historical median, weight floor heavier
    floor_to_median = listing.floor_price_eur / median_sale if median_sale > 0 else 1.0
    if floor_to_median < 0.85:
        base_fair = 0.65 * listing.floor_price_eur + 0.35 * median_sale
    else:
        base_fair = 0.60 * median_sale + 0.40 * listing.floor_price_eur

    # Bounded, confidence-weighted news/catalyst adjustment
    raw_news_pct = 0.0
    for sig in signals or []:
        raw_news_pct += sig.price_impact_pct * sig.confidence
    clamped_news_pct = max(-MAX_NEWS_ADJUSTMENT_PCT, min(MAX_NEWS_ADJUSTMENT_PCT, raw_news_pct))
    news_adj_eur = round(base_fair * clamped_news_pct, 4)
    fair_value_eur = max(0.01, round(base_fair + news_adj_eur, 4))

    # Realistic exit cost deductions
    # 1) Marketplace seller fee (charged on expected exit price)
    fee_eur = round(fair_value_eur * (fee_bps / 10_000.0), 4)
    # 2) FX / crypto volatility spread buffer (SOL/ETH/EUR conversion drag)
    fx_spread_eur = round(listing.ask_price_eur * (spread_bps / 10_000.0), 4)
    # 3) Liquidity & bid-ask exit slippage discount (2% base + up to 6% for slow turnover)
    illiquidity_pct = 0.02 + 0.06 * (1.0 - liquidity_score)
    liquidity_discount_eur = round(fair_value_eur * illiquidity_pct, 4)

    net_exit_eur = fair_value_eur - fee_eur - liquidity_discount_eur
    net_expected_profit_eur = round(net_exit_eur - listing.ask_price_eur - fx_spread_eur, 4)
    expected_roi = round(net_expected_profit_eur / listing.ask_price_eur, 4) if listing.ask_price_eur > 0 else -1.0

    rejections: list[str] = []
    if sales_count < config.min_recent_sales_30d:
        rejections.append(
            f"Low liquidity: {sales_count} sales in 30d < min {config.min_recent_sales_30d}"
        )
    if estimated_days_to_sell > config.max_estimated_days_to_sell:
        rejections.append(
            f"Slow turnover: est. {estimated_days_to_sell:.1f}d to sell > max {config.max_estimated_days_to_sell:.1f}d"
        )
    if listing.ask_price_eur > listing.floor_price_eur * 1.05:
        rejections.append(
            f"Ask €{listing.ask_price_eur:.2f} exceeds 105% of current floor €{listing.floor_price_eur:.2f}"
        )
    if floor_to_median < 0.70:
        rejections.append(
            f"Falling-knife warning: floor €{listing.floor_price_eur:.2f} is {floor_to_median:.0%} of median €{median_sale:.2f}"
        )
    if net_expected_profit_eur < config.min_net_profit_eur:
        rejections.append(
            f"Net expected profit €{net_expected_profit_eur:.2f} < threshold €{config.min_net_profit_eur:.2f}"
        )
    if expected_roi < config.min_expected_roi:
        rejections.append(
            f"Expected ROI {expected_roi:.1%} < threshold {config.min_expected_roi:.1%}"
        )

    return ValuationResult(
        card_slug=listing.card_slug,
        player_slug=listing.player_slug,
        ask_price_eur=round(listing.ask_price_eur, 4),
        fair_value_eur=round(fair_value_eur, 4),
        median_sale_eur=round(median_sale, 4),
        floor_price_eur=round(listing.floor_price_eur, 4),
        news_adjustment_eur=round(news_adj_eur, 4),
        fee_eur=fee_eur,
        fx_spread_eur=fx_spread_eur,
        liquidity_discount_eur=liquidity_discount_eur,
        net_expected_profit_eur=net_expected_profit_eur,
        expected_roi=expected_roi,
        recent_sales_30d=sales_count,
        estimated_days_to_sell=round(estimated_days_to_sell, 2),
        liquidity_score=round(liquidity_score, 3),
        passed=len(rejections) == 0,
        rejection_reasons=rejections,
    )


def build_buy_intent(
    listing: MarketListing,
    valuation: ValuationResult,
    rationale: str,
) -> TradeIntent:
    """Build a structured TradeIntent JSON from a passing valuation."""
    action = TradeAction.BUY_OFFER if listing.listing_type == "single_sale_offer" else TradeAction.BID_AUCTION
    return TradeIntent(
        action=action,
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
