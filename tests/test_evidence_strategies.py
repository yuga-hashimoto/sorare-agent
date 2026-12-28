"""Tests for specific TokenOffer deal types, evidence valuation, and taker/maker strategies."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from sorare_agent.api.queries import PLAYER_TOKEN_PRICES_QUERY
from sorare_agent.config import AgentConfig, ExecutionMode
from sorare_agent.execution.executor import OrderExecutor
from sorare_agent.models import (
    SECONDARY_DEAL_TYPE,
    CatalystType,
    MarketListing,
    NewsSignal,
    Rarity,
    SaleRecord,
    TradeAction,
    TradeIntent,
    utc_now,
)
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.safety.guardrails import HardGuardrails
from sorare_agent.services.sync import sync_player_prices
from sorare_agent.storage.db import Database
from sorare_agent.trading.paper_broker import PaperBroker
from sorare_agent.trading.strategies import get_strategy
from sorare_agent.trading.valuation import evaluate_listing

RATES = {"eth": {"eur": 1456.26, "gbp": 1218.59, "sol": 26.3377, "usd": 1555.38}}


def _setup(tmp_path: Path, **kwargs):
    cfg = AgentConfig(
        db_path=tmp_path / "test.db",
        audit_log_path=tmp_path / "audit.jsonl",
        reports_dir=tmp_path / "reports",
        kill_switch_file=tmp_path / "STOP",
        **kwargs,
    )
    db = Database(cfg.db_path)
    audit = AuditLogger(db, cfg.audit_log_path)
    guardrails = HardGuardrails(cfg, db, audit)
    broker = PaperBroker(cfg, db, guardrails, audit)
    return cfg, db, audit, guardrails, broker


def _sale(
    sale_id: str,
    price: float,
    *,
    deal_type: str = SECONDARY_DEAL_TYPE,
    days_ago: float = 1.0,
    player: str = "p1",
    in_season: bool = True,
) -> SaleRecord:
    return SaleRecord(
        sale_id=sale_id,
        player_slug=player,
        card_slug=f"card-{sale_id}",
        rarity=Rarity.LIMITED,
        price_eur=price,
        deal_type=deal_type,
        in_season=in_season,
        sold_at=utc_now() - timedelta(days=days_ago),
    )


def _listing(ask: float = 2.0, floor: float = 4.0, listing_id: str = "SingleSaleOffer:cheap") -> MarketListing:
    return MarketListing(
        listing_id=listing_id,
        listing_type="single_sale_offer",
        card_slug="p1-2026-limited-1",
        asset_id="asset-1",
        player_slug="p1",
        player_name="Player 1",
        club_slug="club-a",
        league_slug="laliga",
        rarity=Rarity.LIMITED,
        in_season=True,
        ask_price_eur=ask,
        floor_price_eur=floor,
    )


def test_token_prices_query_requests_specific_token_offer_type() -> None:
    q = PLAYER_TOKEN_PRICES_QUERY
    assert "deal" in q and "__typename" in q
    assert "... on TokenOffer" in q
    assert "type" in q
    assert "from" in q
    # Only one tokenPrices root field per query
    assert q.count("tokenPrices(") == 1


def test_deal_type_evidence_defaults_to_single_sale_offer_and_excludes_ambiguous(tmp_path: Path) -> None:
    _cfg, db, *_ = _setup(tmp_path)
    db.record_sale(_sale("sale", 4.0, deal_type="SINGLE_SALE_OFFER"))
    db.record_sale(_sale("buy", 3.0, deal_type="SINGLE_BUY_OFFER"))
    db.record_sale(_sale("ambiguous", 4.0, deal_type="TokenOffer"))
    db.record_sale(_sale("primary", 9.0, deal_type="TokenPrimaryOffer"))

    sales = db.get_recent_sales("p1", Rarity.LIMITED, in_season=True)
    assert [s.sale_id for s in sales] == ["sale"]
    assert sales[0].deal_type == "SINGLE_SALE_OFFER"


@pytest.mark.asyncio
async def test_sync_stores_token_offer_type_and_updates_legacy_ambiguous_row(tmp_path: Path) -> None:
    _cfg, db, *_ = _setup(tmp_path)
    db.record_sale(_sale("tp-1", 4.0, deal_type="TokenOffer"))

    class _Client:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        async def execute(self, query: str, variables: dict | None = None, max_retries: int = 3):
            if "ConfigQuery" in query:
                return {"config": {"exchangeRate": {"id": "er", "rates": RATES}}}
            assert "from" in (variables or {})
            self.calls.append(variables or {})
            return {
                "tokens": {
                    "tokenPrices": [
                        {
                            "id": "tp-1",
                            "date": utc_now().isoformat(),
                            "amounts": {"eurCents": 400, "referenceCurrency": "EUR"},
                            "card": {"slug": "c1", "inSeasonEligible": True},
                            "deal": {"__typename": "TokenOffer", "type": "SINGLE_SALE_OFFER"},
                        },
                        {
                            "id": "tp-2",
                            "date": utc_now().isoformat(),
                            "amounts": {"eurCents": 300, "referenceCurrency": "EUR"},
                            "card": {"slug": "c1", "inSeasonEligible": True},
                            "deal": {"__typename": "TokenOffer", "type": "SINGLE_BUY_OFFER"},
                        },
                    ]
                }
            }

    client = _Client()
    res = await sync_player_prices(client, db, ["p1"], Rarity.LIMITED)  # type: ignore[arg-type]
    assert res["sales_recorded"] == 2
    sales = db.get_recent_sales("p1", Rarity.LIMITED, in_season=True)
    assert [s.sale_id for s in sales] == ["tp-1"]
    assert sales[0].deal_type == "SINGLE_SALE_OFFER"
    # one request per (player, season class)
    assert len(client.calls) == 2
    assert {c["seasonEligibility"] for c in client.calls} == {"IN_SEASON", "CLASSIC"}


def test_valuation_exit_value_is_min_of_weighted_median_and_competing_floor_undercut() -> None:
    cfg = AgentConfig(floor_undercut_pct=0.05)
    # Recent sales near 5.0; older at 3.0 -> weighted median favors recent ~5
    sales = [
        _sale("a", 5.0, days_ago=1),
        _sale("b", 5.0, days_ago=2),
        _sale("c", 5.0, days_ago=3),
        _sale("d", 3.0, days_ago=25),
        _sale("e", 3.0, days_ago=26),
    ]
    listing = _listing(ask=2.0, floor=4.0)
    res = evaluate_listing(listing, sales, cfg, competing_floor_eur=4.0)
    # exit value before news/fees is min(weighted median, 4.0*0.95=3.8)
    assert res.fair_value_eur == pytest.approx(3.8, abs=0.05)
    assert res.median_sale_eur > 4.0


def test_valuation_defaults_min_profit_and_roi_and_live_fee() -> None:
    cfg = AgentConfig()
    assert cfg.min_net_profit_eur == pytest.approx(0.30)
    assert cfg.min_expected_roi == pytest.approx(0.15)
    sales = [_sale(f"s{i}", 4.0, days_ago=1 + i * 0.1) for i in range(6)]
    listing = _listing(ask=2.0, floor=4.0)
    base = evaluate_listing(listing, sales, cfg, competing_floor_eur=4.0, market_fee_bps=500)
    high_fee = evaluate_listing(listing, sales, cfg, competing_floor_eur=4.0, market_fee_bps=2000)
    assert high_fee.fee_eur > base.fee_eur
    assert high_fee.net_expected_profit_eur < base.net_expected_profit_eur


def test_valuation_rejects_stale_wide_dispersion_and_falling_trend() -> None:
    cfg = AgentConfig(max_sale_age_days=7, max_sales_dispersion_ratio=0.40)
    stale = [_sale(f"s{i}", 4.0, days_ago=20 + i) for i in range(5)]
    stale_res = evaluate_listing(_listing(), stale, cfg, competing_floor_eur=4.0)
    assert stale_res.passed is False
    assert any("stale" in r.lower() for r in stale_res.rejection_reasons)

    dispersed = [
        _sale("d1", 1.0, days_ago=1),
        _sale("d2", 1.2, days_ago=2),
        _sale("d3", 4.0, days_ago=3),
        _sale("d4", 8.0, days_ago=4),
        _sale("d5", 10.0, days_ago=5),
    ]
    wide_res = evaluate_listing(_listing(), dispersed, cfg, competing_floor_eur=10.0)
    assert wide_res.passed is False
    assert any("dispersion" in r.lower() for r in wide_res.rejection_reasons)

    falling = [
        _sale("f1", 10.0, days_ago=10),
        _sale("f2", 10.0, days_ago=9),
        _sale("f3", 10.0, days_ago=8),
        _sale("f4", 5.0, days_ago=2),
        _sale("f5", 5.0, days_ago=1),
    ]
    fall_res = evaluate_listing(_listing(), falling, cfg, competing_floor_eur=8.0)
    assert fall_res.passed is False
    assert any("fall" in r.lower() for r in fall_res.rejection_reasons)


def test_news_cannot_turn_a_rejection_into_a_buy() -> None:
    cfg = AgentConfig(min_net_profit_eur=0.30, min_expected_roi=0.15)
    sales = [_sale(f"s{i}", 4.0, days_ago=1 + i * 0.1) for i in range(6)]
    # Ask leaves too little profit before news
    listing = _listing(ask=3.3, floor=4.0)
    base = evaluate_listing(listing, sales, cfg, competing_floor_eur=4.0)
    assert base.passed is False
    bullish = NewsSignal(
        player_slug="p1",
        confidence=1.0,
        catalyst_type=CatalystType.LINEUP_STARTER,
        horizon_days=7,
        price_impact_pct=0.20,
        summary="very positive",
    )
    with_news = evaluate_listing(listing, sales, cfg, [bullish], competing_floor_eur=4.0)
    assert with_news.passed is False
    assert any("news" in r.lower() for r in with_news.rejection_reasons)


def test_two_strategies_share_interface_and_maker_bids_below_trailing_median(tmp_path: Path) -> None:
    _cfg, _db, *_ = _setup(tmp_path)
    taker = get_strategy("taker")
    maker = get_strategy("maker")
    assert taker.name == "taker" and maker.name == "maker"

    sales = [_sale(f"s{i}", 5.0, days_ago=1 + i * 0.2) for i in range(8)]
    cfg = AgentConfig(min_expected_roi=0.15)
    seller = evaluate_listing(_listing(ask=2.0, floor=4.5), sales, cfg, competing_floor_eur=4.5)
    assert seller.passed is True

    maker_eval = maker.evaluate(
        player_slug="p1",
        rarity=Rarity.LIMITED,
        in_season=True,
        recent_sales=sales,
        config=cfg,
        competing_floor_eur=4.8,
    )
    assert maker_eval.valuation.passed is True
    assert maker_eval.intent is not None
    assert maker_eval.intent.strategy == "maker"
    assert maker_eval.intent.price_eur < 5.0
    assert maker_eval.intent.price_eur <= 5.0 * cfg.maker_bid_ratio_to_median + 1e-9
    assert maker_eval.intent.price_eur >= 5.0 * cfg.maker_bid_ratio_to_median - 0.5


@pytest.mark.asyncio
async def test_maker_is_paper_only_executor_refuses_approval_and_auto(tmp_path: Path) -> None:
    for mode in (ExecutionMode.APPROVAL, ExecutionMode.AUTO):
        cfg, db, audit, guardrails, broker = _setup(tmp_path / mode.value, mode=mode)
        executor = OrderExecutor(cfg, db, guardrails, audit, broker)
        intent = TradeIntent(
            action=TradeAction.BID_AUCTION,
            strategy="maker",
            card_slug="p1-maker",
            player_slug="p1",
            price_eur=4.0,
            market_median_eur=5.0,
            market_floor_eur=4.8,
            reason="maker bid",
        )
        res = await executor.process_intent(intent, human_approved=True)
        assert res["executed"] is False
        assert res["status"] in ("blocked", "rejected")
        assert any("maker" in r.lower() for r in res.get("reasons", []))
        assert db.get_trade_intent(intent.intent_id)["status"] == "blocked"


def test_maker_paper_bid_reserves_budget_and_fills_on_later_buy_offer(tmp_path: Path) -> None:
    cfg, db, audit, guardrails, broker = _setup(tmp_path, max_budget_eur=100.0)
    intent = TradeIntent(
        action=TradeAction.BID_AUCTION,
        strategy="maker",
        card_slug="p1-maker",
        player_slug="p1",
        club_slug="club-a",
        league_slug="laliga",
        price_eur=4.0,
        market_median_eur=5.0,
        market_floor_eur=4.8,
        reason="maker bid",
    )
    res = broker.place_maker_bid(intent, target_exit_eur=5.0)
    assert res["executed"] is True
    assert res["status"] == "open"
    stats = db.get_daily_stats("paper")
    assert stats["deployed_eur"] == pytest.approx(4.0)
    assert db.get_open_positions("paper") == []

    # A SINGLE_SALE_OFFER below bid must NOT fill a maker bid
    db.record_sale(_sale("sale-below", 3.0, deal_type="SINGLE_SALE_OFFER"))
    broker.mark_and_settle({}, as_of=utc_now() + timedelta(hours=1))
    assert len(db.get_open_positions("paper")) == 0

    # A later SINGLE_BUY_OFFER at or below our bid fills it
    sale = SaleRecord(
        sale_id="buy-fill",
        player_slug="p1",
        card_slug="card-buy-fill",
        rarity=Rarity.LIMITED,
        price_eur=3.8,
        deal_type="SINGLE_BUY_OFFER",
        in_season=True,
        sold_at=utc_now() + timedelta(minutes=5),
    )
    db.record_sale(sale)
    broker.mark_and_settle({}, as_of=sale.sold_at + timedelta(minutes=1))
    positions = db.get_open_positions("paper")
    assert len(positions) == 1
    assert positions[0]["strategy"] == "maker"
    assert positions[0]["entry_price_eur"] <= 4.0


def test_maker_paper_bid_expires_and_releases_budget(tmp_path: Path) -> None:
    cfg, db, audit, guardrails, broker = _setup(tmp_path, maker_bid_ttl_hours=2.0)
    intent = TradeIntent(
        action=TradeAction.BID_AUCTION,
        strategy="maker",
        card_slug="p1-maker",
        player_slug="p1",
        club_slug="club-a",
        league_slug="laliga",
        price_eur=4.0,
        market_median_eur=5.0,
        market_floor_eur=4.8,
        reason="maker bid",
    )
    broker.place_maker_bid(intent, target_exit_eur=5.0)
    assert db.get_daily_stats("paper")["deployed_eur"] == pytest.approx(4.0)
    broker.mark_and_settle({}, as_of=utc_now() + timedelta(hours=3))
    assert db.get_daily_stats("paper")["deployed_eur"] == pytest.approx(0.0)
    # Even a later buy offer after expiry must not fill
    sale = SaleRecord(
        sale_id="buy-late",
        player_slug="p1",
        card_slug="card-buy-late",
        rarity=Rarity.LIMITED,
        price_eur=3.0,
        deal_type="SINGLE_BUY_OFFER",
        in_season=True,
        sold_at=utc_now() + timedelta(hours=4),
    )
    db.record_sale(sale)
    broker.mark_and_settle({}, as_of=sale.sold_at + timedelta(minutes=1))
    assert db.get_open_positions("paper") == []
