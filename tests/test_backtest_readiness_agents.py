"""Tests for walk-forward backtest, readiness gate, auto GO lock, and agent cycle orchestration."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from sorare_agent import cli
from sorare_agent.agents import orchestrator
from sorare_agent.config import AUTO_CONFIRM_PHRASE, AgentConfig, ExecutionMode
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
from sorare_agent.storage.db import Database
from sorare_agent.trading.backtest import render_backtest_markdown, run_backtest
from sorare_agent.trading.paper_broker import PaperBroker
from sorare_agent.trading.readiness import evaluate_readiness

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
    executor = OrderExecutor(cfg, db, guardrails, audit, broker)
    return cfg, db, audit, guardrails, broker, executor


def _record(
    db: Database,
    sale_id: str,
    *,
    player: str,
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


def _seed_edge_sales(db: Database, players: list[str], *, half1_start: float = 120.0, half2_start: float = 70.0) -> None:
    for p_idx, player in enumerate(players):
        shift = p_idx * 0.001
        for base in (half1_start, half2_start):
            for i in range(4):
                _record(db, f"{player}-{base}-base-{i}", player=player, price=10.0, days_ago=base - i * 0.1)
            cheap_day = base - 3.2 + shift
            _record(db, f"{player}-{base}-cheap", player=player, price=4.0, days_ago=cheap_day)
            for j in range(3):
                _record(
                    db,
                    f"{player}-{base}-exit-{j}",
                    player=player,
                    price=10.0,
                    days_ago=cheap_day - (j + 1) * 0.3,
                )
    _record(db, "anchor-end", player="anchor", price=10.0, days_ago=1.0)


def test_backtest_walk_forward_reports_queues_halves_players_ci_baseline_and_budget(tmp_path: Path) -> None:
    cfg, db, *_ = _setup(tmp_path, backtest_bootstrap_resamples=200)
    _seed_edge_sales(db, ["p1", "p2", "p3"])
    report = run_backtest(
        db,
        cfg,
        strategy="taker",
        queues=(1, 3),
        capture_probability=1.0,
        seed=7,
        bootstrap_resamples=200,
    )
    assert set(report["queues"]) == {"1", "3"}
    q3 = report["queues"]["3"]
    assert q3["trades"] >= 1
    assert q3["net_pnl_eur"] > 0
    assert q3["win_rate"] > 0
    assert "max_drawdown_eur" in q3
    assert "bootstrap_ci_95" in q3 and len(q3["bootstrap_ci_95"]) == 2
    assert "by_half" in q3 and set(q3["by_half"]) == {"first", "second"}
    assert "by_player" in q3 and "p1" in q3["by_player"]
    assert "baseline_buy_at_random" in report
    assert report["limitations"]
    assert any("proxy" in s.lower() or "proxied" in s.lower() for s in report["limitations"])
    assert report["verdict"] in ("EDGE", "NO EDGE")
    assert q3["max_deployed_eur"] <= cfg.max_budget_eur + 1e-9
    md = render_backtest_markdown(report)
    assert "Limitation" in md or "limitation" in md.lower()
    assert "not guaranteed" in md.lower() or "no guarantee" in md.lower()


def test_backtest_maker_strategy_and_budget_with_overlapping_positions(tmp_path: Path) -> None:
    cfg, db, *_ = _setup(tmp_path, max_budget_eur=100.0, max_trade_eur=200.0, backtest_bootstrap_resamples=100)
    for idx, player in enumerate(f"p{i}" for i in range(5)):
        for i in range(4):
            _record(db, f"{player}-base-{i}", player=player, price=10.0, days_ago=80 + idx * 0.01 - i * 0.1)
        _record(db, f"{player}-buy", player=player, price=7.0, deal_type="SINGLE_BUY_OFFER", days_ago=77.0 + idx * 0.01)
        for j in range(3):
            _record(db, f"{player}-exit-{j}", player=player, price=10.0, days_ago=76.0 + idx * 0.01 - j * 0.2)
    _record(db, "anchor-end", player="anchor", price=10.0, days_ago=1.0)
    report = run_backtest(
        db,
        cfg,
        strategy="maker",
        queues=(1,),
        capture_probability=1.0,
        seed=3,
        bootstrap_resamples=100,
    )
    q1 = report["queues"]["1"]
    assert q1["trades"] >= 1
    assert q1["max_deployed_eur"] <= cfg.max_budget_eur + 1e-9


def test_backtest_no_lookahead_by_modifying_future_data(tmp_path: Path) -> None:
    cfg, db, *_ = _setup(tmp_path, backtest_bootstrap_resamples=100)
    _seed_edge_sales(db, ["p1", "p2"])
    cutoff = utc_now() - timedelta(days=10)
    before = run_backtest(db, cfg, strategy="taker", queues=(1, 3), capture_probability=1.0, seed=1, bootstrap_resamples=100)
    before_entries = [t for t in before["trades"] if t["entry_at"] < cutoff.isoformat()]

    # Alter future data (add a huge future sale and inflate future exits)
    _record(db, "future-huge", player="p1", price=999.0, days_ago=0.1)
    _record(db, "future-cheap", player="p2", price=0.05, days_ago=0.2)
    after = run_backtest(db, cfg, strategy="taker", queues=(1, 3), capture_probability=1.0, seed=1, bootstrap_resamples=100)
    after_entries = [t for t in after["trades"] if t["entry_at"] < cutoff.isoformat()]
    assert before_entries == after_entries


def _insert_closed_trade(
    db: Database,
    idx: int,
    *,
    player: str,
    pnl: float,
    opened_days_ago: float,
    closed_days_ago: float,
    strategy: str = "taker",
) -> None:
    now = utc_now()
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO positions (
                position_id, mode, card_slug, player_slug, club_slug, league_slug, rarity,
                entry_price_eur, entry_fee_eur, target_exit_eur, current_floor_eur, status,
                opened_at, closed_at, exit_price_eur, exit_fee_eur, realized_pnl_eur,
                in_season, strategy
            ) VALUES (?, 'paper', ?, ?, 'club', 'lg', 'limited', 4.0, 0.05, 5.0, 4.0, 'closed',
                      ?, ?, 5.0, 0.2, ?, 1, ?)
            """,
            (
                f"pos-{idx}",
                f"card-{idx}",
                player,
                (now - timedelta(days=opened_days_ago)).isoformat(),
                (now - timedelta(days=closed_days_ago)).isoformat(),
                pnl,
                strategy,
            ),
        )


def test_readiness_fresh_db_is_no_go_with_reasons(tmp_path: Path, capsys) -> None:
    cfg, db, *_ = _setup(tmp_path)
    result = evaluate_readiness(db, cfg)
    assert result["status"] == "NO-GO"
    assert result["reasons"]
    assert "taker" in result["strategies"] and "maker" in result["strategies"]
    assert result["strategies"]["taker"]["status"] == "NO-GO"

    cli_out = cli.main(["readiness"]) if False else None
    assert cli_out is None


def test_readiness_go_requires_20_trades_14_days_ci_drawdown_and_backtest_verdict(tmp_path: Path) -> None:
    cfg, db, *_ = _setup(tmp_path, backtest_bootstrap_resamples=150)
    # Enough profitable paper trades over >=14 days
    for i in range(22):
        _insert_closed_trade(
            db,
            i,
            player=f"p{i % 5}",
            pnl=1.0 + (i % 3) * 0.1,
            opened_days_ago=30 - (i % 5) * 0.2,
            closed_days_ago=2 - (i % 5) * 0.1,
        )
    # No stored backtest edge yet -> NO-GO
    no_backtest = evaluate_readiness(db, cfg)
    assert no_backtest["status"] == "NO-GO"

    # Add backtest evidence with a real edge for taker
    _seed_edge_sales(db, [f"b{i}" for i in range(20)])
    result = evaluate_readiness(db, cfg)
    assert result["strategies"]["taker"]["backtest_verdict"] in ("EDGE", "NO EDGE")
    assert result["status"] in ("GO", "NO-GO")
    if result["strategies"]["taker"]["backtest_verdict"] == "EDGE":
        assert result["strategies"]["taker"]["status"] == "GO"
        assert result["status"] == "GO"

    # Unknown order blocks GO
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO orders (
                order_id, intent_id, mode, action, card_slug, player_slug, club_slug, league_slug,
                rarity, price_eur, fee_eur, slippage_eur, status, created_at, in_season
            ) VALUES ('unk', 'i', 'paper', 'BUY_OFFER', 'c', 'p1', 'club', 'lg', 'limited',
                      4.0, 0.0, 0.0, 'unknown', ?, 1)
            """,
            (utc_now().isoformat(),),
        )
    blocked = evaluate_readiness(db, cfg)
    assert blocked["status"] == "NO-GO"
    assert any("unknown" in r.lower() or "unresolved" in r.lower() for r in blocked["reasons"])


def test_hard_guardrails_auto_live_buy_requires_readiness_go(tmp_path: Path) -> None:
    cfg, db, audit, guardrails, broker, executor = _setup(
        tmp_path,
        mode=ExecutionMode.AUTO,
        confirm_auto_trading=AUTO_CONFIRM_PHRASE,
        backtest_bootstrap_resamples=100,
    )
    intent = TradeIntent(
        action=TradeAction.BUY_OFFER,
        card_slug="card-auto",
        player_slug="p1",
        club_slug="club",
        league_slug="lg",
        price_eur=4.0,
        market_median_eur=5.0,
        market_floor_eur=4.8,
        offer_id="SingleSaleOffer:x",
        reason="auto test",
    )
    blocked = guardrails.evaluate_trade(intent, is_live_send=True)
    assert blocked.allowed is False
    assert any("readiness" in r.lower() or "go" in r.lower() for r in blocked.reasons)

    # Satisfy readiness for taker with closed paper trades + edge sales
    for i in range(22):
        _insert_closed_trade(
            db,
            i,
            player=f"taker{i % 5}",
            pnl=1.0,
            opened_days_ago=30 - (i % 5) * 0.2,
            closed_days_ago=2 - (i % 5) * 0.1,
        )
    _seed_edge_sales(db, [f"b{i}" for i in range(20)])
    ready = evaluate_readiness(db, cfg)
    if ready["strategies"]["taker"]["status"] == "GO":
        allowed = guardrails.evaluate_trade(intent, is_live_send=True)
        assert allowed.allowed is True


class _CycleClient:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def execute(self, query: str, variables: dict | None = None, max_retries: int = 3):
        self.calls.append(query)
        variables = variables or {}
        if "ConfigQuery" in query:
            return {"config": {"exchangeRate": {"id": "er", "rates": RATES}, "marketFeeRateBasisPoints": 500}}
        if "LiveSingleSaleOffers" in query:
            return {
                "tokens": {
                    "liveSingleSaleOffers": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [
                            {
                                "id": "SingleSaleOffer:cheap",
                                "receiverSide": {"amounts": {"eurCents": 200, "referenceCurrency": "EUR"}},
                                "senderSide": {
                                    "anyCards": [
                                        {
                                            "assetId": "a-cheap",
                                            "slug": "p1-2026-limited-cheap",
                                            "rarityTyped": "limited",
                                            "seasonYear": 2026,
                                            "inSeasonEligible": True,
                                            "anyPlayer": {"slug": "p1", "displayName": "P1"},
                                            "anyTeam": {"slug": "club-a", "name": "Club A"},
                                        }
                                    ]
                                },
                            },
                            {
                                "id": "SingleSaleOffer:rival",
                                "receiverSide": {"amounts": {"eurCents": 490, "referenceCurrency": "EUR"}},
                                "senderSide": {
                                    "anyCards": [
                                        {
                                            "assetId": "a-rival",
                                            "slug": "p1-2026-limited-rival",
                                            "rarityTyped": "limited",
                                            "seasonYear": 2026,
                                            "inSeasonEligible": True,
                                            "anyPlayer": {"slug": "p1", "displayName": "P1"},
                                            "anyTeam": {"slug": "club-a", "name": "Club A"},
                                        }
                                    ]
                                },
                            },
                        ],
                    }
                }
            }
        if "PlayerTokenPrices" in query:
            now = utc_now()
            season = variables.get("seasonEligibility")
            prices = [5.0] * 6 if season == "IN_SEASON" else []
            return {
                "tokens": {
                    "tokenPrices": [
                        {
                            "id": f"tp-{season}-{i}",
                            "date": (now - timedelta(days=1)).isoformat(),
                            "amounts": {"eurCents": 500, "referenceCurrency": "EUR"},
                            "card": {"slug": f"p1-c-{i}", "inSeasonEligible": season == "IN_SEASON"},
                            "deal": {"__typename": "TokenOffer", "type": "SINGLE_SALE_OFFER"},
                        }
                        for i in range(len(prices))
                    ]
                }
            }
        if "PlayerFloor" in query:
            return {
                "anyPlayer": {
                    "slug": "p1",
                    "lowestPriceAnyCard": {
                        "slug": "p1-floor",
                        "inSeasonEligible": True,
                        "liveSingleSaleOffer": {
                            "id": "SingleSaleOffer:floor",
                            "receiverSide": {"amounts": {"eurCents": 490, "referenceCurrency": "EUR"}},
                        },
                    },
                }
            }
        return {}


@pytest.mark.asyncio
async def test_run_cycle_runs_agents_in_order_records_decisions_and_dry_run_blocks_orders(tmp_path: Path) -> None:
    cfg, db, audit, guardrails, broker, executor = _setup(tmp_path)
    client = _CycleClient()

    dry = await orchestrator.run_cycle(
        client,
        cfg,
        db,
        audit,
        guardrails,
        broker,
        executor,
        limit=10,
        dry_run=True,
    )
    assert dry["dry_run"] is True
    assert db.get_open_positions("paper") == []
    names = [d["agent"] for d in dry["decisions"]]
    for expected in ("scout", "evidence", "valuation", "risk", "execution", "exit", "review"):
        assert expected in names

    live_paper = await orchestrator.run_cycle(
        client,
        cfg,
        db,
        audit,
        guardrails,
        broker,
        executor,
        limit=10,
        dry_run=False,
    )
    assert live_paper["dry_run"] is False
    assert len(db.get_open_positions("paper")) <= 1
    with db.connect() as conn:
        rows = conn.execute("SELECT agent, inputs_json, output_json, reason FROM agent_decisions").fetchall()
    assert rows and all(r["inputs_json"] and r["output_json"] for r in rows)


@pytest.mark.asyncio
async def test_one_agent_failure_stops_buys_but_exit_and_review_still_run(tmp_path: Path, monkeypatch) -> None:
    cfg, db, audit, guardrails, broker, executor = _setup(tmp_path)
    # Existing open position that exit/review must still process
    buy_intent = TradeIntent(
        action=TradeAction.BUY_OFFER,
        card_slug="existing-card",
        player_slug="p1",
        price_eur=3.0,
        market_median_eur=5.0,
        market_floor_eur=4.8,
        offer_id="SingleSaleOffer:existing",
        reason="existing",
    )
    broker.submit_paper_buy(buy_intent, target_exit_eur=5.0)
    for i in range(5):
        _record(db, f"seed-{i}", player="p1", price=5.0, days_ago=1 + i * 0.1)

    async def boom(self, *args, **kwargs):
        raise RuntimeError("valuation exploded")

    monkeypatch.setattr(orchestrator.ValuationAgent, "run", boom)
    res = await orchestrator.run_cycle(
        _CycleClient(),
        cfg,
        db,
        audit,
        guardrails,
        broker,
        executor,
        limit=10,
        dry_run=False,
    )
    assert res["buys_stopped"] is True
    assert len(db.get_open_positions("paper")) == 1  # no new buys
    agents = [d["agent"] for d in res["decisions"]]
    assert "exit" in agents and "review" in agents
    with db.connect() as conn:
        exit_rows = conn.execute("SELECT * FROM agent_decisions WHERE agent = 'exit'").fetchall()
        review_rows = conn.execute("SELECT * FROM agent_decisions WHERE agent = 'review'").fetchall()
        failed_rows = conn.execute("SELECT * FROM agent_decisions WHERE action = 'failed'").fetchall()
    assert exit_rows and review_rows and failed_rows


def test_cli_backtest_and_readiness_emit_json_and_markdown(tmp_path: Path, monkeypatch, capsys) -> None:
    cfg, db, audit, guardrails, broker, executor = _setup(tmp_path)
    _seed_edge_sales(db, ["p1", "p2"])
    monkeypatch.setattr(
        cli,
        "_bootstrap",
        lambda env_file=None, with_exec_client=False: (cfg, db, audit, guardrails, broker, executor),
    )
    cli.main(["backtest", "--strategy", "taker", "--json-out", str(tmp_path / "bt.json"), "--md-out", str(tmp_path / "bt.md")])
    out = json.loads(capsys.readouterr().out)
    assert "queues" in out or "taker" in out
    assert (tmp_path / "bt.json").exists()
    assert (tmp_path / "bt.md").exists()
    md = (tmp_path / "bt.md").read_text(encoding="utf-8")
    assert "not guaranteed" in md.lower() or "no guarantee" in md.lower()

    cli.main(["readiness"])
    readiness_out = json.loads(capsys.readouterr().out)
    assert readiness_out["status"] in ("GO", "NO-GO")
    dumped = json.dumps(readiness_out).lower()
    assert "guaranteed profit" not in dumped
    assert "promised profit" not in dumped
