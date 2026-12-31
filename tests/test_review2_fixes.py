"""Regression tests for Task 2 review findings (survivorship, gates, freshness, exits, cycle)."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from sorare_agent import cli
from sorare_agent.agents import orchestrator
from sorare_agent.agents.evidence import EvidenceAgent
from sorare_agent.agents.exit import ExitAgent
from sorare_agent.agents.scout import ScoutAgent
from sorare_agent.api.queries import LIVE_SINGLE_SALE_OFFERS_QUERY
from sorare_agent.config import AgentConfig, ExecutionMode
from sorare_agent.execution.executor import OrderExecutor
from sorare_agent.models import (
    SECONDARY_DEAL_TYPE,
    Rarity,
    SaleRecord,
    TradeAction,
    TradeIntent,
    utc_now,
)
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.safety.guardrails import HardGuardrails
from sorare_agent.services.scan import run_scan_pipeline
from sorare_agent.storage.db import Database
from sorare_agent.trading import readiness as readiness_module
from sorare_agent.trading import stats as stats_module
from sorare_agent.trading.backtest import run_backtest
from sorare_agent.trading.paper_broker import PaperBroker
from sorare_agent.trading.readiness import evaluate_readiness, strategy_readiness_status

RATES = {"eth": {"eur": 1456.26, "gbp": 1218.59, "sol": 26.3377, "usd": 1555.38}}


def _setup(tmp_path: Path, **kwargs):
    cfg = AgentConfig(
        db_path=tmp_path / "r2.db",
        audit_log_path=tmp_path / "audit.jsonl",
        reports_dir=tmp_path / "reports",
        kill_switch_file=tmp_path / "STOP",
        **kwargs,
    )
    db = Database(cfg.db_path)
    audit = AuditLogger(db, cfg.audit_log_path)
    guardrails = HardGuardrails(cfg, db, audit)
    broker = PaperBroker(cfg, db, guardrails, audit)
    executor = OrderExecutor(cfg, db, guardrails, audit, broker)
    return cfg, db, audit, guardrails, broker, executor


def _record(
    db: Database,
    sale_id: str,
    *,
    player: str = "p1",
    price: float,
    days_ago: float,
    deal_type: str = SECONDARY_DEAL_TYPE,
    in_season: bool = True,
) -> None:
    db.record_sale(
        SaleRecord(
            sale_id=sale_id,
            player_slug=player,
            card_slug=f"{player}-card-{sale_id}",
            rarity=Rarity.LIMITED,
            price_eur=price,
            deal_type=deal_type,
            in_season=in_season,
            sold_at=utc_now() - timedelta(days=days_ago),
        )
    )


# --- 1. Backtest survivorship bias / forced exits / baseline ---


def test_equity_curve_and_verdict(tmp_path: Path) -> None:
    cfg, db, *_ = _setup(tmp_path, backtest_bootstrap_resamples=100)
    # Collapsing market: prices fall steadily over 120 days for two players.
    for p_idx, player in enumerate(("p1", "p2")):
        for i in range(90):
            days_ago = 120 - i + p_idx * 0.01
            price = max(0.5, 10.0 - i * 0.1)
            _record(db, f"{player}-drop-{i}", player=player, price=price, days_ago=days_ago)
    report = run_backtest(
        db,
        cfg,
        strategy="taker",
        queues=(1, 3),
        capture_probability=1.0,
        seed=5,
        bootstrap_resamples=100,
    )
    q3 = report["queues"]["3"]
    assert q3["trades"] >= 1
    assert q3["net_pnl_eur"] < 0
    assert q3["win_rate"] < 1.0
    assert report["verdict"] == "NO EDGE"
    assert "exit_reasons" in q3
    assert set(q3["exit_reasons"]) == {"target", "stop_loss", "max_holding", "end_of_data"}
    assert sum(q3["exit_reasons"].values()) == q3["trades"]
    assert all("exit_reason" in t for t in q3["trades_detail"])
    baseline = report["baseline_buy_at_random"]
    assert baseline["exit_reasons"]
    assert sum(baseline["exit_reasons"].values()) == baseline["trades"]


def test_backtest_counts_unsold_trade_and_skips_late_entries(tmp_path: Path) -> None:
    cfg, db, *_ = _setup(tmp_path, max_holding_days=10, backtest_bootstrap_resamples=50)
    # p1: baseline high sales, one cheap entry, then no resale; p2 event extends data end by 12d
    for i in range(5):
        _record(db, f"p1-base-{i}", player="p1", price=10.0, days_ago=41 + i * 0.1)
    _record(db, "p1-cheap", player="p1", price=4.0, days_ago=30.0)
    _record(db, "p2-end", player="p2", price=10.0, days_ago=1.0)
    report = run_backtest(
        db,
        cfg,
        strategy="taker",
        queues=(1, 3),
        capture_probability=1.0,
        seed=1,
        bootstrap_resamples=50,
    )
    q1 = report["queues"]["1"]
    assert q1["trades"] >= 1
    assert q1["entries"] == q1["trades"]
    assert sum(q1["exit_reasons"].values()) == q1["entries"]
    assert any(t["exit_reason"] in ("max_holding", "end_of_data", "stop_loss") for t in q1["trades_detail"])
    assert "skipped_late_entries" in q1


def test_backtest_edge_requires_trade_player_and_half_thresholds(tmp_path: Path) -> None:
    cfg, db, *_ = _setup(tmp_path, backtest_bootstrap_resamples=100)
    # Only 2 players -> < 5 distinct players, so NO EDGE even if profitable
    for player in ("p1", "p2"):
        for base_day in (80.0, 45.0):
            for i in range(4):
                _record(db, f"{player}-{base_day}-base-{i}", player=player, price=10.0, days_ago=base_day - i * 0.1)
            _record(db, f"{player}-{base_day}-cheap", player=player, price=4.0, days_ago=base_day - 3.0)
            for j in range(3):
                _record(
                    db,
                    f"{player}-{base_day}-exit-{j}",
                    player=player,
                    price=10.0,
                    days_ago=base_day - 4.0 - j * 0.1,
                )
    report = run_backtest(
        db, cfg, strategy="taker", queues=(3,), capture_probability=1.0, seed=2, bootstrap_resamples=100
    )
    assert report["verdict"] == "NO EDGE"
    assert any("30" in r or "trades" in r.lower() for r in report["verdict_reasons"])
    assert any("players" in r.lower() or "5" in r for r in report["verdict_reasons"])


def test_backtest_edge_passes_with_enough_trades_players_and_halves(tmp_path: Path) -> None:
    cfg, db, *_ = _setup(tmp_path, backtest_bootstrap_resamples=100)
    # 10 players x 2 halves x 2 cheap entries = 40 profitable queue=3 trades
    for p_idx in range(10):
        player = f"edge{p_idx}"
        for base_day in (150.0, 70.0):
            shift = p_idx * 0.01
            for round_idx in range(2):
                start = base_day - round_idx * 8.0
                for i in range(4):
                    _record(db, f"{player}-{start}-base-{i}", player=player, price=10.0, days_ago=start - i * 0.1 + shift)
                _record(db, f"{player}-{start}-cheap", player=player, price=4.0, days_ago=start - 3.1 + shift)
                for j in range(3):
                    _record(
                        db,
                        f"{player}-{start}-exit-{j}",
                        player=player,
                        price=10.0,
                        days_ago=start - 4.0 - j * 0.1 + shift,
                    )
    _record(db, "anchor-end", player="anchor", price=10.0, days_ago=1.0)
    report = run_backtest(
        db, cfg, strategy="taker", queues=(1, 3), capture_probability=1.0, seed=3, bootstrap_resamples=100
    )
    q3 = report["queues"]["3"]
    assert q3["trades"] >= 30
    assert len(q3["by_player"]) >= 5
    assert q3["by_half"]["first"]["trades"] >= 10
    assert q3["by_half"]["second"]["trades"] >= 10
    assert report["verdict"] == "EDGE", report["verdict_reasons"]


# --- 3. Readiness recompute + open losers ---


def _insert_closed(db: Database, idx: int, *, player: str, pnl: float, opened_days: float, closed_days: float) -> None:
    now = utc_now()
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO positions (
                position_id, mode, strategy, card_slug, player_slug, club_slug, league_slug, rarity,
                entry_price_eur, entry_fee_eur, target_exit_eur, current_floor_eur, status,
                opened_at, closed_at, exit_price_eur, exit_fee_eur, realized_pnl_eur, in_season
            ) VALUES (?, 'paper', 'taker', ?, ?, 'club', 'lg', 'limited', 4.0, 0.1, 5.0, 4.0, 'closed',
                      ?, ?, 5.0, 0.2, ?, 1)
            """,
            (
                f"closed-{idx}",
                f"card-{idx}",
                player,
                (now - timedelta(days=opened_days)).isoformat(),
                (now - timedelta(days=closed_days)).isoformat(),
                pnl,
            ),
        )


def _insert_open(db: Database, *, entry: float = 20.0, floor: float, profit_closed: int = 20) -> None:
    now = utc_now()
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO positions (
                position_id, mode, strategy, card_slug, player_slug, club_slug, league_slug, rarity,
                entry_price_eur, entry_fee_eur, target_exit_eur, current_floor_eur, status,
                opened_at, in_season
            ) VALUES ('open-loser', 'paper', 'taker', 'card-open', 'p-open', 'club', 'lg', 'limited',
                      ?, 0.2, 25.0, ?, 'open', ?, 1)
            """,
            (entry, floor, (now - timedelta(days=5)).isoformat()),
        )
        _ = profit_closed


def test_readiness_ignores_stored_edge_and_recomputes(tmp_path: Path, monkeypatch) -> None:
    cfg, db, *_ = _setup(tmp_path, backtest_bootstrap_resamples=100)
    for i in range(22):
        _insert_closed(db, i, player=f"p{i % 5}", pnl=1.0, opened_days=30 - i * 0.2, closed_days=2.0)
    # Even with a stored EDGE payload, readiness must recompute and see NO EDGE.
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO backtest_results (strategy, queue, verdict, ci_lower_eur, mean_profit_eur, payload_json, created_at)
            VALUES ('taker', 3, 'EDGE', 1.0, 2.0, ?, ?)
            """,
            (json.dumps({"verdict": "EDGE", "strategy": "taker"}), utc_now().isoformat()),
        )
    calls = {"taker": 0}

    def fake_run_backtest(db_arg, config_arg, *, strategy="taker", **kwargs):
        calls[strategy] = calls.get(strategy, 0) + 1
        return {"strategy": strategy, "verdict": "NO EDGE", "verdict_reasons": ["no edge"]}

    monkeypatch.setattr(readiness_module, "run_backtest", fake_run_backtest)
    result = evaluate_readiness(db, cfg)
    assert result["strategies"]["taker"]["status"] == "NO-GO"
    assert result["strategies"]["taker"]["backtest_verdict"] == "NO EDGE"
    assert calls["taker"] == 1

    ok, reasons = strategy_readiness_status(db, cfg, "taker")
    assert ok is False and reasons
    # strategy_readiness_status should compute only the requested strategy
    assert calls["taker"] == 2
    assert calls.get("maker", 0) == 1


def test_readiness_counts_open_losing_positions_in_ci_and_drawdown(tmp_path: Path, monkeypatch) -> None:
    cfg, db, *_ = _setup(tmp_path, backtest_bootstrap_resamples=100)
    for i in range(20):
        _insert_closed(db, i, player=f"p{i % 5}", pnl=1.0, opened_days=30 - i * 0.2, closed_days=2.0 - (i % 3) * 0.05)
    _insert_open(db, entry=20.0, floor=0.5)
    monkeypatch.setattr(
        readiness_module,
        "run_backtest",
        lambda *a, **k: {"strategy": k.get("strategy", "taker"), "verdict": "EDGE", "verdict_reasons": []},
    )
    result = evaluate_readiness(db, cfg)
    taker = result["strategies"]["taker"]
    assert taker["status"] == "NO-GO"
    assert taker["open_positions_marked"] >= 1
    assert any("drawdown" in r.lower() or "CI" in r or "Bootstrap" in r for r in taker["reasons"])


# --- 4/5. Cycle settlement and late maker fills / time ordering ---


@pytest.mark.asyncio
async def test_run_cycle_refreshes_settles_and_completes_maker_flow(tmp_path: Path) -> None:
    cfg, db, audit, guard, broker, executor = _setup(tmp_path, scan_request_budget=6)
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
        in_season=True,
        reason="maker bid",
    )
    bid_res = broker.place_maker_bid(intent, target_exit_eur=5.0)
    assert bid_res["executed"] is True
    t_bid = utc_now()
    buy_at = t_bid + timedelta(minutes=1)

    class _FlowClient:
        def __init__(self) -> None:
            self.phase = 0
            self.calls: list[tuple[str, dict]] = []

        async def execute(self, query: str, variables: dict | None = None, max_retries: int = 3):
            v = dict(variables or {})
            self.calls.append((query, v))
            if "ConfigQuery" in query:
                return {"config": {"exchangeRate": {"id": "er", "rates": RATES}, "marketFeeRateBasisPoints": 500}}
            if "LiveSingleSaleOffers" in query:
                return {
                    "tokens": {
                        "liveSingleSaleOffers": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [],
                        }
                    }
                }
            if "PlayerTokenPrices" in query:
                if v.get("seasonEligibility") != "IN_SEASON":
                    return {"tokens": {"tokenPrices": []}}
                if self.phase == 0:
                    rows = [
                        {
                            "id": "flow-buy-offer",
                            "date": buy_at.isoformat(),
                            "amounts": {"eurCents": 380, "referenceCurrency": "EUR"},
                            "card": {"slug": "other-card", "inSeasonEligible": True},
                            "deal": {"__typename": "TokenOffer", "type": "SINGLE_BUY_OFFER"},
                        }
                    ]
                else:
                    rows = [
                        {
                            "id": "flow-sell-sale-1",
                            "date": (t_bid + timedelta(minutes=6)).isoformat(),
                            "amounts": {"eurCents": 520, "referenceCurrency": "EUR"},
                            "card": {"slug": "other-card-2", "inSeasonEligible": True},
                            "deal": {"__typename": "TokenOffer", "type": "SINGLE_SALE_OFFER"},
                        },
                        {
                            "id": "flow-sell-sale-2",
                            "date": (t_bid + timedelta(minutes=7)).isoformat(),
                            "amounts": {"eurCents": 530, "referenceCurrency": "EUR"},
                            "card": {"slug": "other-card-3", "inSeasonEligible": True},
                            "deal": {"__typename": "TokenOffer", "type": "SINGLE_SALE_OFFER"},
                        },
                    ]
                return {"tokens": {"tokenPrices": rows}}
            if "PlayerFloor" in query:
                return {
                    "anyPlayer": {
                        "slug": v.get("playerSlug"),
                        "lowestPriceAnyCard": {
                            "slug": "floor",
                            "inSeasonEligible": True,
                            "liveSingleSaleOffer": {
                                "id": "SingleSaleOffer:floor",
                                "receiverSide": {"amounts": {"eurCents": 480, "referenceCurrency": "EUR"}},
                            },
                        },
                    }
                }
            return {}

    client = _FlowClient()
    cycle1 = await orchestrator.run_cycle(
        client,
        cfg,
        db,
        audit,
        guard,
        broker,
        executor,
        limit=5,
        dry_run=False,
        now=t_bid + timedelta(minutes=5),
    )
    assert "paper_settlement" in cycle1
    assert len(db.get_open_positions("paper")) == 1
    with db.connect() as conn:
        active = conn.execute("SELECT * FROM paper_listings WHERE status = 'active'").fetchall()
    assert len(active) == 1

    client.phase = 1
    cycle2 = await orchestrator.run_cycle(
        client,
        cfg,
        db,
        audit,
        guard,
        broker,
        executor,
        limit=5,
        dry_run=False,
        now=buy_at + timedelta(minutes=10),
    )
    assert "paper_settlement" in cycle2
    assert db.get_open_positions("paper") == []
    closed = db.get_closed_positions("paper")
    assert len(closed) == 1
    assert closed[0]["realized_pnl_eur"] > 0
    # Active refresh happened before the empty scout offer request
    evidence_players = [
        v.get("playerSlug")
        for q, v in client.calls
        if "PlayerTokenPrices" in q
    ]
    assert evidence_players and evidence_players[0] == "p1"


def test_late_observed_maker_fill_before_expiry_still_fills(tmp_path: Path) -> None:
    cfg, db, audit, guard, broker, _exec = _setup(tmp_path, maker_bid_ttl_hours=2.0)
    intent = TradeIntent(
        action=TradeAction.BID_AUCTION,
        strategy="maker",
        card_slug="p1-maker-late",
        player_slug="p1",
        price_eur=4.0,
        market_median_eur=5.0,
        market_floor_eur=4.8,
        reason="late fill",
    )
    broker.place_maker_bid(intent, target_exit_eur=5.0)
    with db.connect() as conn:
        row = dict(conn.execute("SELECT * FROM paper_maker_orders WHERE order_id = ?", (
            conn.execute("SELECT order_id FROM paper_maker_orders").fetchone()[0],
        )).fetchone())
    created = __import__("datetime").datetime.fromisoformat(row["created_at"])
    sale = SaleRecord(
        sale_id="late-buy",
        player_slug="p1",
        card_slug="other",
        rarity=Rarity.LIMITED,
        price_eur=3.9,
        deal_type="SINGLE_BUY_OFFER",
        in_season=True,
        sold_at=created + timedelta(minutes=30),
    )
    db.record_sale(sale)
    broker.mark_and_settle({}, as_of=created + timedelta(hours=3))
    assert len(db.get_open_positions("paper")) == 1


def test_listing_sale_vs_forced_exit_processed_in_time_order(tmp_path: Path) -> None:
    cfg, db, audit, guard, broker, _exec = _setup(tmp_path, max_holding_days=21)
    now = utc_now()
    intent = TradeIntent(
        action=TradeAction.BUY_OFFER,
        card_slug="c-time",
        player_slug="p1",
        price_eur=5.0,
        market_median_eur=6.0,
        market_floor_eur=5.5,
        offer_id="SingleSaleOffer:b",
        reason="buy",
    )
    res = broker.submit_paper_buy(intent, target_exit_eur=6.0)
    pos_id = res["position_id"]
    with db.connect() as conn:
        conn.execute(
            "UPDATE positions SET opened_at = ?, current_floor_eur = 5.0 WHERE position_id = ?",
            ((now - timedelta(days=25)).isoformat(), pos_id),
        )
    broker.submit_paper_listing(
        TradeIntent(
            action=TradeAction.LIST_FOR_SALE,
            card_slug="c-time",
            player_slug="p1",
            price_eur=6.0,
            market_median_eur=6.0,
            market_floor_eur=5.5,
            position_id=pos_id,
            reason="list",
        )
    )
    with db.connect() as conn:
        conn.execute(
            "UPDATE paper_listings SET listed_at = ?, created_at = ? WHERE position_id = ?",
            ((now - timedelta(days=5)).isoformat(), (now - timedelta(days=5)).isoformat(), pos_id),
        )
    # Sale after the max-holding deadline (now-4d) but before now: forced exit should win
    db.record_sale(
        SaleRecord(
            sale_id="sale-after-deadline",
            player_slug="p1",
            card_slug="other",
            rarity=Rarity.LIMITED,
            price_eur=6.5,
            deal_type="SINGLE_SALE_OFFER",
            in_season=True,
            sold_at=now - timedelta(hours=2),
        )
    )
    closed = broker.mark_and_settle({}, as_of=now)
    assert closed and closed[0]["reason"] == "max_holding_period_exit"
    assert closed[0]["exit_price_eur"] == pytest.approx(5.0 * (1.0 - cfg.exit_bid_discount), abs=0.01)


# --- 6. Fetch-time freshness ---


@pytest.mark.asyncio
async def test_freshness_uses_fetch_time_and_never_falls_back_to_stale(tmp_path: Path) -> None:
    cfg, db, audit, guard, broker, executor = _setup(tmp_path, max_evidence_age_hours=72.0)
    now = utc_now()
    old_sale = SaleRecord(
        sale_id="old-sale",
        player_slug="p1",
        card_slug="c",
        rarity=Rarity.LIMITED,
        price_eur=5.0,
        deal_type=SECONDARY_DEAL_TYPE,
        in_season=True,
        sold_at=now - timedelta(days=10),
    )
    db.record_sale(old_sale)
    db.record_floor_snapshot(
        player_slug="p1",
        rarity=Rarity.LIMITED,
        in_season=True,
        floor_price_eur=4.8,
        listing_id="SingleSaleOffer:f",
    )
    db.record_market_fetch("p1", Rarity.LIMITED, True, fetched_at=now - timedelta(minutes=1))

    class _FailClient:
        def __init__(self) -> None:
            self.calls = 0

        async def execute(self, *args, **kwargs):
            self.calls += 1
            raise AssertionError("fresh quiet player should not be fetched")

    client = _FailClient()
    agent = EvidenceAgent(cfg, db)
    res = await agent.run(
        client,
        groups={("p1", Rarity.LIMITED, True): []},
        rates=RATES,
        now=now,
    )
    assert client.calls == 0
    assert len(res.evidence[("p1", Rarity.LIMITED, True)]["sales"]) == 1

    # Backdated fetch time => stale evidence must be refetched, never silently reused.
    db.record_market_fetch("p1", Rarity.LIMITED, True, fetched_at=now - timedelta(hours=100))

    class _ErrorClient:
        async def execute(self, *args, **kwargs):
            raise RuntimeError("boom")

    res2 = await agent.run(
        _ErrorClient(),
        groups={("p1", Rarity.LIMITED, True): []},
        rates=RATES,
        now=now,
    )
    assert res2.evidence[("p1", Rarity.LIMITED, True)]["sales"] == []
    assert res2.evidence[("p1", Rarity.LIMITED, True)]["floor"] is None


# --- 7. Own-floor rival fetch ---


def _offer(offer_id: str, player: str, price: float) -> dict:
    return {
        "id": offer_id,
        "receiverSide": {"amounts": {"eurCents": round(price * 100), "referenceCurrency": "EUR"}},
        "senderSide": {
            "anyCards": [
                {
                    "assetId": f"asset-{offer_id}",
                    "slug": f"{player}-2026-limited-{offer_id}",
                    "rarityTyped": "limited",
                    "seasonYear": 2026,
                    "inSeasonEligible": True,
                    "anyPlayer": {"slug": player, "displayName": player},
                    "anyTeam": {"slug": "club", "name": "Club"},
                }
            ]
        },
    }


class _OwnFloorClient:
    def __init__(self, *, rival: dict | None) -> None:
        self.rival = rival
        self.calls: list[tuple[str, dict]] = []

    async def execute(self, query: str, variables: dict | None = None, max_retries: int = 3):
        v = dict(variables or {})
        self.calls.append((query, v))
        if "ConfigQuery" in query:
            return {"config": {"exchangeRate": {"id": "er", "rates": RATES}, "marketFeeRateBasisPoints": 500}}
        if "LiveSingleSaleOffers" in query:
            if v.get("playerSlug"):
                nodes = [_offer("cheap", "p-owned", 2.0)]
                if self.rival is not None:
                    nodes.append(self.rival)
            else:
                nodes = [_offer("cheap", "p-owned", 2.0)]
            return {
                "tokens": {
                    "liveSingleSaleOffers": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": nodes,
                    }
                }
            }
        if "PlayerTokenPrices" in query:
            season = v.get("seasonEligibility")
            prices = [5.0] * 6 if season == "IN_SEASON" else []
            now = utc_now()
            return {
                "tokens": {
                    "tokenPrices": [
                        {
                            "id": f"tp-{season}-{i}",
                            "date": (now - timedelta(days=1)).isoformat(),
                            "amounts": {"eurCents": 500, "referenceCurrency": "EUR"},
                            "card": {"slug": f"p-owned-{i}", "inSeasonEligible": season == "IN_SEASON"},
                            "deal": {"__typename": "TokenOffer", "type": "SINGLE_SALE_OFFER"},
                        }
                        for i in range(len(prices))
                    ]
                }
            }
        if "PlayerFloor" in query:
            return {
                "anyPlayer": {
                    "slug": v.get("playerSlug"),
                    "lowestPriceAnyCard": {
                        "slug": "cheap",
                        "inSeasonEligible": True,
                        "liveSingleSaleOffer": {
                            "id": "cheap",
                            "receiverSide": {"amounts": {"eurCents": 200, "referenceCurrency": "EUR"}},
                        },
                    },
                }
            }
        return {}


@pytest.mark.asyncio
async def test_own_floor_taker_fetches_rival_and_rejects_if_none(tmp_path: Path) -> None:
    cfg, db, *_rest, executor = _setup(tmp_path / "a")
    client = _OwnFloorClient(rival=_offer("rival", "p-owned", 4.9))
    await run_scan_pipeline(client, db, cfg, executor, limit=10)  # type: ignore[arg-type]
    assert len(db.get_open_positions("paper")) == 1
    rival_calls = [v for q, v in client.calls if "LiveSingleSaleOffers" in q and v.get("playerSlug") == "p-owned"]
    assert rival_calls

    cfg_b, db_b, *_rest_b, executor_b = _setup(tmp_path / "b")
    client_b = _OwnFloorClient(rival=None)
    res_b = await run_scan_pipeline(client_b, db_b, cfg_b, executor_b, limit=10)  # type: ignore[arg-type]
    assert res_b["passed_ev_candidates"] == 0
    assert db_b.get_open_positions("paper") == []


# --- 8. Scout newest-first backward paging / updatedAfter / no resume cursor ---


def _scout_page(
    nodes: list[dict],
    *,
    has_previous: bool = False,
    start_cursor: str | None = None,
) -> dict:
    return {
        "pageInfo": {
            "hasPreviousPage": has_previous,
            "startCursor": start_cursor,
            "hasNextPage": False,
            "endCursor": None,
        },
        "nodes": nodes,
    }


class _ScoutClient:
    def __init__(self, pages: list[dict] | None = None) -> None:
        self.pages = list(pages or [])
        self.calls: list[dict] = []

    async def execute(self, query: str, variables: dict | None = None, max_retries: int = 3):
        v = dict(variables or {})
        if "ConfigQuery" in query:
            return {"config": {"exchangeRate": {"id": "er", "rates": RATES}, "marketFeeRateBasisPoints": 500}}
        if "LiveSingleSaleOffers" in query:
            self.calls.append(v)
            page = self.pages.pop(0) if self.pages else _scout_page([])
            return {"tokens": {"liveSingleSaleOffers": page}}
        return {}


@pytest.mark.asyncio
async def test_scout_reads_newest_first_and_pages_backward(tmp_path: Path) -> None:
    cfg, db, *_ = _setup(tmp_path, scan_page_size=2, scan_max_pages=2)
    t0 = utc_now()
    client = _ScoutClient(
        [
            _scout_page(
                [_offer("a", "p-a", 2.0), _offer("b", "p-b", 3.0)],
                has_previous=True,
                start_cursor="start-1",
            ),
            _scout_page(
                [_offer("c", "p-c", 4.0), _offer("d", "p-d", 5.0)],
                has_previous=False,
                start_cursor="start-2",
            ),
        ]
    )
    scout = ScoutAgent(cfg, db)
    result = await scout.run(client, limit=10, now=t0)

    assert len(client.calls) == 2
    first, second = client.calls
    for call in (first, second):
        assert call["last"] == 2
        assert "first" not in call
        assert "after" not in call
        assert call["updatedAfter"] == (t0 - timedelta(minutes=15)).isoformat()
    assert "before" not in first
    assert second["before"] == "start-1"
    # Nodes arrive ascending within each page; newest-first iteration reverses them.
    assert [listing.listing_id for listing in result.listings] == ["b", "a", "d", "c"]
    assert result.scanned_limited == 4
    assert result.coverage_partial is False


@pytest.mark.asyncio
async def test_scout_updated_after_is_later_of_last_scan_and_lookback(tmp_path: Path) -> None:
    cfg, db, *_ = _setup(tmp_path)
    t0 = utc_now()
    lookback = t0 - timedelta(minutes=15)
    scout = ScoutAgent(cfg, db)

    # Missing last_scan_at -> now - lookback.
    client = _ScoutClient()
    result = await scout.run(client, limit=10, now=t0)
    assert client.calls[0]["updatedAfter"] == lookback.isoformat()
    assert result.updated_after == lookback.isoformat()

    # Stored last_scan_at older than lookback -> now - lookback.
    db.save_scan_state(last_scan_at=(t0 - timedelta(hours=1)).isoformat())
    client = _ScoutClient()
    await scout.run(client, limit=10, now=t0)
    assert client.calls[0]["updatedAfter"] == lookback.isoformat()

    # Stored last_scan_at newer than lookback -> stored timestamp.
    stored = (t0 - timedelta(minutes=5)).isoformat()
    db.save_scan_state(last_scan_at=stored)
    client = _ScoutClient()
    result = await scout.run(client, limit=10, now=t0)
    assert client.calls[0]["updatedAfter"] == stored
    assert result.updated_after == stored

    # Unparseable last_scan_at -> now - lookback.
    db.save_scan_state(last_scan_at="not-a-timestamp")
    client = _ScoutClient()
    await scout.run(client, limit=10, now=t0)
    assert client.calls[0]["updatedAfter"] == lookback.isoformat()


@pytest.mark.asyncio
async def test_scout_ignores_and_clears_stale_resume_state(tmp_path: Path) -> None:
    cfg, db, *_ = _setup(tmp_path, scan_max_pages=1)
    t0 = utc_now()
    db.save_scan_state(
        last_scan_at=(t0 - timedelta(days=3)).isoformat(),
        resume_cursor="stale-cursor",
        resume_updated_after=(t0 - timedelta(days=3)).isoformat(),
        coverage_partial=True,
    )
    scout = ScoutAgent(cfg, db)
    client = _ScoutClient(
        [_scout_page([_offer("a", "p-a", 2.0)], has_previous=True, start_cursor="s1")]
    )
    result = await scout.run(client, limit=10, now=t0)

    assert "before" not in client.calls[0]
    assert client.calls[0]["updatedAfter"] == (t0 - timedelta(minutes=15)).isoformat()
    assert not hasattr(result, "resume_cursor")

    state = db.get_scan_state()
    assert state["last_scan_at"] == t0.isoformat()
    assert state["resume_cursor"] is None
    assert state["resume_updated_after"] is None
    assert state["coverage_partial"] is True

    # The next cycle starts from set time, never from a carried backlog cursor.
    client2 = _ScoutClient([_scout_page([])])
    result2 = await scout.run(client2, limit=10, now=t0 + timedelta(minutes=10))
    assert "before" not in client2.calls[0]
    assert client2.calls[0]["updatedAfter"] == t0.isoformat()
    assert result2.coverage_partial is False
    assert db.get_scan_state()["resume_cursor"] is None


@pytest.mark.asyncio
async def test_scout_limit_keeps_newest_and_marks_partial_when_nodes_skipped(
    tmp_path: Path,
) -> None:
    cfg, db, *_ = _setup(tmp_path, scan_page_size=3, scan_max_pages=2)
    t0 = utc_now()
    client = _ScoutClient(
        [
            _scout_page(
                [_offer("old", "p-old", 2.0), _offer("mid", "p-mid", 3.0), _offer("new", "p-new", 4.0)]
            )
        ]
    )
    result = await ScoutAgent(cfg, db).run(client, limit=2, now=t0)

    assert [listing.listing_id for listing in result.listings] == ["new", "mid"]
    assert result.scanned_limited == 2
    assert result.coverage_partial is True
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_scout_limit_reached_at_clean_page_boundary_is_complete(tmp_path: Path) -> None:
    cfg, db, *_ = _setup(tmp_path, scan_page_size=2, scan_max_pages=2)
    t0 = utc_now()
    client = _ScoutClient(
        [_scout_page([_offer("a", "p-a", 2.0), _offer("b", "p-b", 3.0)])]
    )
    result = await ScoutAgent(cfg, db).run(client, limit=2, now=t0)

    assert [listing.listing_id for listing in result.listings] == ["b", "a"]
    assert result.coverage_partial is False


@pytest.mark.asyncio
async def test_scout_limit_reached_with_previous_page_is_partial(tmp_path: Path) -> None:
    cfg, db, *_ = _setup(tmp_path, scan_page_size=2, scan_max_pages=3)
    t0 = utc_now()
    client = _ScoutClient(
        [
            _scout_page(
                [_offer("a", "p-a", 2.0), _offer("b", "p-b", 3.0)],
                has_previous=True,
                start_cursor="s1",
            )
        ]
    )
    result = await ScoutAgent(cfg, db).run(client, limit=2, now=t0)

    assert [listing.listing_id for listing in result.listings] == ["b", "a"]
    assert result.coverage_partial is True
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_scout_scan_max_pages_stop_marks_partial_only_when_older_pages_remain(
    tmp_path: Path,
) -> None:
    t0 = utc_now()

    cfg, db, *_ = _setup(tmp_path / "partial", scan_page_size=2, scan_max_pages=1)
    client = _ScoutClient(
        [
            _scout_page(
                [_offer("a", "p-a", 2.0), _offer("b", "p-b", 3.0)],
                has_previous=True,
                start_cursor="s1",
            )
        ]
    )
    result = await ScoutAgent(cfg, db).run(client, limit=10, now=t0)
    assert [listing.listing_id for listing in result.listings] == ["b", "a"]
    assert result.pages == 1
    assert result.coverage_partial is True

    cfg2, db2, *_ = _setup(tmp_path / "complete", scan_page_size=2, scan_max_pages=1)
    client2 = _ScoutClient(
        [_scout_page([_offer("a", "p-a", 2.0), _offer("b", "p-b", 3.0)])]
    )
    result2 = await ScoutAgent(cfg2, db2).run(client2, limit=10, now=t0)
    assert [listing.listing_id for listing in result2.listings] == ["b", "a"]
    assert result2.coverage_partial is False


@pytest.mark.asyncio
async def test_scout_dedupes_same_listing_across_pages(tmp_path: Path) -> None:
    cfg, db, *_ = _setup(tmp_path, scan_page_size=2, scan_max_pages=2)
    t0 = utc_now()
    duplicate = _offer("dup", "p-dup", 3.0)
    client = _ScoutClient(
        [
            _scout_page(
                [_offer("a", "p-a", 2.0), duplicate],
                has_previous=True,
                start_cursor="s1",
            ),
            _scout_page([duplicate, _offer("c", "p-c", 4.0)]),
        ]
    )
    result = await ScoutAgent(cfg, db).run(client, limit=10, now=t0)

    assert [listing.listing_id for listing in result.listings] == ["dup", "a", "c"]
    assert result.scanned_limited == 3


def test_offer_query_has_no_first_default_and_supports_last_before() -> None:
    query = LIVE_SINGLE_SALE_OFFERS_QUERY
    assert "$first: Int" in query
    assert "$first: Int = 8" not in query
    assert "$last: Int" in query
    assert "$before: String" in query
    assert "last: $last" in query
    assert "before: $before" in query
    assert "hasPreviousPage" in query
    assert "startCursor" in query
    assert "updatedAfter" in query


@pytest.mark.asyncio
async def test_scout_applies_offer_page_size_cap_to_last(tmp_path: Path) -> None:
    cfg, db, *_ = _setup(tmp_path, scan_page_size=50, scan_max_pages=1)
    t0 = utc_now()

    class _AnonymousLikeClient(_ScoutClient):
        def __init__(self) -> None:
            super().__init__([_scout_page([])])
            self.requested: list[int] = []

        def offer_page_size(self, requested: int) -> int:
            self.requested.append(requested)
            return min(requested, 8)

    client = _AnonymousLikeClient()
    await ScoutAgent(cfg, db).run(client, limit=60, now=t0)
    assert client.requested == [50]
    assert client.calls[0]["last"] == 8
    assert "first" not in client.calls[0]


@pytest.mark.asyncio
async def test_fetch_rival_floor_still_pages_forward_with_first_after(tmp_path: Path) -> None:
    from sorare_agent.services.market_evidence import fetch_rival_floor

    cfg, db, *_ = _setup(tmp_path, scan_page_size=2, scan_max_pages=2)
    t0 = utc_now()

    class _RivalClient:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        async def execute(self, query: str, variables: dict | None = None, max_retries: int = 3):
            v = dict(variables or {})
            self.calls.append(v)
            if v.get("after") is None:
                return {
                    "tokens": {
                        "liveSingleSaleOffers": {
                            "pageInfo": {"hasNextPage": True, "endCursor": "cursor-1"},
                            "nodes": [_offer("r1", "p-r", 5.0)],
                        }
                    }
                }
            return {
                "tokens": {
                    "liveSingleSaleOffers": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [_offer("r2", "p-r", 3.0)],
                    }
                }
            }

    client = _RivalClient()
    cheapest = await fetch_rival_floor(
        client,
        db,
        cfg,
        player_slug="p-r",
        rarity=Rarity.LIMITED,
        in_season=True,
        now=t0,
    )
    assert cheapest == 3.0
    assert len(client.calls) == 2
    assert client.calls[0]["first"] == 2
    assert "last" not in client.calls[0]
    assert "after" not in client.calls[0]
    assert client.calls[1]["first"] == 2
    assert client.calls[1]["after"] == "cursor-1"


@pytest.mark.asyncio
async def test_scan_and_orchestrator_outputs_omit_resume_cursor(tmp_path: Path) -> None:
    cfg, db, audit, guard, broker, executor = _setup(tmp_path)
    client = _OwnFloorClient(rival=_offer("rival", "p-owned", 4.9))

    scan_result = await run_scan_pipeline(client, db, cfg, executor, limit=10)  # type: ignore[arg-type]
    assert "resume_cursor" not in scan_result

    cycle_result = await orchestrator.run_cycle(
        client, cfg, db, audit, guard, broker, executor, limit=10, dry_run=True
    )
    scout_decisions = [d for d in cycle_result["decisions"] if d.get("agent") == "scout"]
    assert scout_decisions
    assert "resume_cursor" not in scout_decisions[0]["output"]


# --- 9. run-cycle both default ---


@pytest.mark.asyncio
async def test_run_cycle_defaults_to_both_strategies_in_paper(tmp_path: Path) -> None:
    cfg, db, audit, guard, broker, executor = _setup(tmp_path)
    parser = cli.build_parser()
    args = parser.parse_args(["run-cycle", "--dry-run"])
    assert args.strategy == "both"

    client = _OwnFloorClient(rival=_offer("rival", "p-owned", 4.9))
    res = await orchestrator.run_cycle(
        client, cfg, db, audit, guard, broker, executor, limit=10, dry_run=True
    )
    assert res["strategy"] == "both"
    strategies = {
        opp.get("strategy")
        for d in res["decisions"]
        if d["agent"] == "valuation"
        for opp in d["output"].get("opportunities", [])
    }
    assert "taker" in strategies and "maker" in strategies


# --- 10. asset_id, duplicate live orders, own strategy ---


def test_positions_store_asset_id_and_exit_uses_it_and_own_strategy(tmp_path: Path) -> None:
    cfg, db, audit, guard, broker, executor = _setup(tmp_path)
    _record(db, "s0", price=6.0, days_ago=1)
    intent = TradeIntent(
        action=TradeAction.BUY_OFFER,
        card_slug="c-asset",
        asset_id="asset-123",
        player_slug="p1",
        price_eur=3.0,
        market_median_eur=6.0,
        market_floor_eur=5.8,
        offer_id="SingleSaleOffer:x",
        reason="buy with asset",
    )
    res = broker.submit_paper_buy(intent, target_exit_eur=6.0)
    pos = next(p for p in db.get_open_positions("paper") if p["position_id"] == res["position_id"])
    assert pos["asset_id"] == "asset-123"

    import asyncio

    with db.connect() as conn:
        conn.execute("UPDATE positions SET strategy = 'maker' WHERE position_id = ?", (res["position_id"],))
    asyncio.run(ExitAgent(cfg, db, executor).run(cycle_id="asset-exit"))
    with db.connect() as conn:
        row = conn.execute(
            "SELECT payload_json FROM trade_intents WHERE action = 'LIST_FOR_SALE' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    payload = json.loads(row["payload_json"])
    assert payload["asset_id"] == "asset-123"
    assert payload["strategy"] == "maker"

    # Duplicate check sees active live listing orders in submitting/unknown/open states
    for status in ("submitting", "unknown", "open"):
        cfg_a, db_a, audit_a, guard_a, broker_a, exec_a = _setup(tmp_path / status, mode=ExecutionMode.APPROVAL)
        _record(db_a, "sa", price=6.0, days_ago=1)
        now_iso = utc_now().isoformat()
        with db_a.connect() as conn:
            conn.execute(
                """
                INSERT INTO positions (
                    position_id, mode, strategy, asset_id, card_slug, player_slug, club_slug, league_slug, rarity,
                    entry_price_eur, entry_fee_eur, target_exit_eur, current_floor_eur, status, opened_at, in_season
                ) VALUES ('p-live', 'approval', 'taker', 'asset-live', 'card-live', 'p1', 'club-a', 'laliga',
                          'limited', 5.0, 0.05, 6.0, 5.8, 'open', ?, 1)
                """,
                (now_iso,),
            )
            conn.execute(
                """
                INSERT INTO orders (
                    order_id, intent_id, mode, action, card_slug, player_slug, club_slug, league_slug,
                    rarity, price_eur, fee_eur, slippage_eur, status, created_at, in_season
                ) VALUES (?, 'i', 'approval', 'LIST_FOR_SALE', 'card-live', 'p1', 'club-a', 'laliga',
                          'limited', 6.0, 0.0, 0.0, ?, ?, 1)
                """,
                (f"ord-{status}", status, now_iso),
            )
        out = asyncio.run(ExitAgent(cfg_a, db_a, exec_a).run(cycle_id=f"dup-{status}"))
        assert out["decisions"] and out["decisions"][0]["already_listed"] is True
        with db_a.connect() as conn:
            pending = conn.execute(
                "SELECT COUNT(*) FROM trade_intents WHERE action = 'LIST_FOR_SALE' AND status = 'pending_approval'"
            ).fetchone()[0]
        assert pending == 0


# --- 11. Maker labeling bypass + approval prompt readiness ---


@pytest.mark.asyncio
async def test_maker_cannot_be_relabelled_taker_to_bypass_gate(tmp_path: Path) -> None:
    cfg, db, audit, guard, broker, executor = _setup(tmp_path, mode=ExecutionMode.APPROVAL)
    sneaky = TradeIntent(
        action=TradeAction.BID_AUCTION,
        strategy="taker",  # relabel attempt; no auction_id => intrinsic maker bid
        card_slug="maker-sneaky",
        player_slug="p1",
        price_eur=4.0,
        market_median_eur=5.0,
        market_floor_eur=4.8,
        reason="bypass attempt",
    )
    res = await executor.process_intent(sneaky, human_approved=True)
    assert res["executed"] is False
    assert any("maker" in r.lower() for r in res.get("reasons", []))
    decision = guard.evaluate_trade(sneaky, is_live_send=True, human_approved=True)
    assert decision.allowed is False

    cfg_p, db_p, audit_p, guard_p, broker_p, executor_p = _setup(tmp_path / "paper")
    res_p = await executor_p.process_intent(sneaky)
    assert res_p["executed"] is True
    assert res_p["status"] == "open"
    assert db_p.get_open_positions("paper") == []


def test_cli_approve_shows_readiness_before_prompt(tmp_path: Path, monkeypatch, capsys) -> None:
    cfg, db, audit, guard, broker, executor = _setup(tmp_path, mode=ExecutionMode.APPROVAL)
    intent = TradeIntent(
        action=TradeAction.BUY_OFFER,
        card_slug="c-app",
        asset_id="a-app",
        player_slug="p1",
        price_eur=4.0,
        market_median_eur=5.0,
        market_floor_eur=4.8,
        offer_id="SingleSaleOffer:a",
        reason="approval test",
    )
    db.save_trade_intent(intent, status="pending_approval", mode="approval")
    monkeypatch.setattr(
        cli,
        "_bootstrap",
        lambda env_file=None, with_exec_client=False: (cfg, db, audit, guard, broker, executor),
    )
    monkeypatch.setattr("sys.stdin", type("S", (), {"isatty": lambda self: True})())
    prompts: list[str] = []

    def fake_input(prompt: str = "") -> str:
        prompts.append(prompt)
        return f"APPROVE:{intent.intent_id}"

    monkeypatch.setattr("builtins.input", fake_input)
    assert prompts == []
    cli.main(["approve", intent.intent_id])
    captured = capsys.readouterr()
    combined = (prompts[0] if prompts else "") + captured.out + captured.err
    assert "NO-GO" in combined
    assert "Closed paper trades" in combined or "reasons" in combined.lower()


# --- 12. Structure / duplication ---


def test_db_module_split_below_800_and_dead_code_removed() -> None:
    import sorare_agent.storage.db as db_mod

    path = Path(db_mod.__file__)
    assert len(path.read_text(encoding="utf-8").splitlines()) < 800
    assert not hasattr(stats_module, "make_block_key_fn")


@pytest.mark.asyncio
async def test_scan_uses_agents_code(tmp_path: Path, monkeypatch) -> None:
    cfg, db, *_rest, executor = _setup(tmp_path)

    async def boom(self, *args, **kwargs):
        raise RuntimeError("scout agent failure")

    monkeypatch.setattr("sorare_agent.agents.scout.ScoutAgent.run", boom)
    with pytest.raises(RuntimeError, match="scout agent failure"):
        await run_scan_pipeline(object(), db, cfg, executor, limit=5)  # type: ignore[arg-type]
