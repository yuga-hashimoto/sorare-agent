"""Unit tests for deterministic EV valuation, fee, FX spread, and liquidity filters."""

from __future__ import annotations

from datetime import timedelta

from sorare_agent.config import AgentConfig
from sorare_agent.models import (
    CatalystType,
    MarketListing,
    NewsSignal,
    Rarity,
    SaleRecord,
    utc_now,
)
from sorare_agent.trading.valuation import evaluate_listing


def _make_sales(prices: list[float], player_slug: str = "player-a") -> list[SaleRecord]:
    now = utc_now()
    return [
        SaleRecord(
            sale_id=f"s-{i}",
            player_slug=player_slug,
            card_slug=f"{player_slug}-2026-limited-{i}",
            rarity=Rarity.LIMITED,
            price_eur=p,
            sold_at=now - timedelta(days=i + 1),
        )
        for i, p in enumerate(prices)
    ]


def test_valuation_passes_undervalued_liquid_listing_with_catalyst() -> None:
    cfg = AgentConfig()
    sales = _make_sales([16.0, 16.5, 17.0, 16.8, 17.2, 16.4, 16.9, 17.1])
    listing = MarketListing(
        listing_id="SingleSaleOffer:1",
        listing_type="single_sale_offer",
        card_slug="player-a-2026-limited-99",
        asset_id="0xabc",
        player_slug="player-a",
        player_name="Player A",
        ask_price_eur=12.0,
        floor_price_eur=15.8,
    )
    signal = NewsSignal(
        player_slug="player-a",
        confidence=0.8,
        catalyst_type=CatalystType.LINEUP_STARTER,
        horizon_days=7,
        price_impact_pct=0.10,
        summary="Named starter after injury recovery",
    )

    res = evaluate_listing(listing, sales, cfg, [signal])
    assert res.passed is True
    assert res.fee_eur > 0
    assert res.fx_spread_eur > 0
    assert res.liquidity_discount_eur > 0
    assert res.net_expected_profit_eur >= cfg.min_net_profit_eur
    assert res.expected_roi >= cfg.min_expected_roi


def test_valuation_rejects_low_liquidity() -> None:
    cfg = AgentConfig(min_recent_sales_30d=4)
    sales = _make_sales([20.0, 21.0])  # only 2 sales in 30d
    listing = MarketListing(
        listing_id="SingleSaleOffer:2",
        listing_type="single_sale_offer",
        card_slug="player-a-2026-limited-100",
        asset_id="0xabc",
        player_slug="player-a",
        player_name="Player A",
        ask_price_eur=12.0,
        floor_price_eur=19.0,
    )
    res = evaluate_listing(listing, sales, cfg)
    assert res.passed is False
    assert any("Low liquidity" in r for r in res.rejection_reasons)


def test_valuation_rejects_thin_margin_after_fees_and_fx() -> None:
    cfg = AgentConfig(market_fee_bps=500, fx_spread_bps=150, min_net_profit_eur=2.0, min_expected_roi=0.12)
    sales = _make_sales([15.0] * 10)
    listing = MarketListing(
        listing_id="SingleSaleOffer:3",
        listing_type="single_sale_offer",
        card_slug="player-a-2026-limited-101",
        asset_id="0xabc",
        player_slug="player-a",
        player_name="Player A",
        ask_price_eur=13.8,
        floor_price_eur=14.8,
    )
    res = evaluate_listing(listing, sales, cfg)
    assert res.passed is False
    assert any("Net expected profit" in r for r in res.rejection_reasons)


def test_valuation_rejects_falling_knife_floor() -> None:
    cfg = AgentConfig()
    sales = _make_sales([20.0] * 8)
    listing = MarketListing(
        listing_id="SingleSaleOffer:4",
        listing_type="single_sale_offer",
        card_slug="player-a-2026-limited-102",
        asset_id="0xabc",
        player_slug="player-a",
        player_name="Player A",
        ask_price_eur=11.0,
        floor_price_eur=12.0,  # 60% of 20.0 median -> falling knife
    )
    res = evaluate_listing(listing, sales, cfg)
    assert res.passed is False
    assert any("Falling-knife" in r for r in res.rejection_reasons)


def test_valuation_clamps_extreme_llm_news_impact() -> None:
    cfg = AgentConfig()
    sales = _make_sales([10.0] * 10)
    listing = MarketListing(
        listing_id="SingleSaleOffer:5",
        listing_type="single_sale_offer",
        card_slug="player-a-2026-limited-103",
        asset_id="0xabc",
        player_slug="player-a",
        player_name="Player A",
        ask_price_eur=9.5,
        floor_price_eur=10.0,
    )
    # Multiple bullish signals attempting to inflate fair value beyond +20%
    signals = [
        NewsSignal(
            player_slug="player-a",
            confidence=1.0,
            catalyst_type=CatalystType.TRANSFER_CONFIRMED,
            horizon_days=14,
            price_impact_pct=0.45,
            summary="Huge hype 1",
        ),
        NewsSignal(
            player_slug="player-a",
            confidence=1.0,
            catalyst_type=CatalystType.MANAGER_PRAISE,
            horizon_days=7,
            price_impact_pct=0.45,
            summary="Huge hype 2",
        ),
    ]
    res = evaluate_listing(listing, sales, cfg, signals)
    # Base fair is 10.0 -> clamped +20% means fair_value_eur <= 12.0
    assert res.fair_value_eur <= 12.01
