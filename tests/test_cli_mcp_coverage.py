"""Coverage-focused tests for CLI commands and both MCP servers (all offline/mocked)."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from sorare_agent import cli
from sorare_agent.config import AgentConfig
from sorare_agent.mcp_servers import exec_server, read_server
from sorare_agent.models import (
    SECONDARY_DEAL_TYPE,
    CatalystType,
    NewsSignal,
    OwnedCard,
    Position,
    Rarity,
    SaleRecord,
    TradeAction,
    TradeIntent,
    utc_now,
)
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.safety.guardrails import HardGuardrails
from sorare_agent.storage.db import Database
from sorare_agent.trading.paper_broker import PaperBroker

RATES = {"eth": {"eur": 1456.26, "gbp": 1218.59, "sol": 26.3377, "usd": 1555.38}}


def _setup(tmp_path: Path, **kwargs):
    cfg = AgentConfig(
        db_path=tmp_path / "cli.db",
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


def _patch(monkeypatch, cfg, db, audit, guardrails, broker, executor=None) -> None:
    monkeypatch.setattr(
        cli,
        "_bootstrap",
        lambda env_file=None, with_exec_client=False: (cfg, db, audit, guardrails, broker, executor),
    )


class _RecordingExecutor:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.exec_client = None
        self.intents: list[TradeIntent] = []

    async def process_intent(self, intent, *, human_approved=False, actor="strategy"):
        self.intents.append(intent)
        return {"executed": False, "status": "pending_approval", "intent_id": intent.intent_id}


class _EmptyMarketClient:
    def __init__(self, *args, **kwargs) -> None:
        pass

    async def execute(self, query: str, variables: dict | None = None, max_retries: int = 3):
        if "ConfigQuery" in query:
            return {
                "config": {
                    "exchangeRate": {"id": "er", "rates": RATES},
                    "marketFeeRateBasisPoints": 500,
                }
            }
        if "LiveSingleSaleOffers" in query:
            return {
                "tokens": {
                    "liveSingleSaleOffers": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [],
                    }
                }
            }
        return {}


def _seed_market(db: Database) -> None:
    now = utc_now()
    for i, price in enumerate([5.0, 5.2, 5.1, 5.3, 5.0, 5.1]):
        db.record_sale(
            SaleRecord(
                sale_id=f"s-{i}",
                player_slug="p1",
                card_slug=f"p1-card-{i}",
                rarity=Rarity.LIMITED,
                price_eur=price,
                deal_type=SECONDARY_DEAL_TYPE,
                in_season=True,
                sold_at=now - timedelta(days=1 + i * 0.1),
            )
        )
    db.record_floor_snapshot(
        player_slug="p1",
        rarity=Rarity.LIMITED,
        in_season=True,
        floor_price_eur=4.8,
        card_slug="p1-floor",
        listing_id="SingleSaleOffer:floor",
    )
    db.record_market_fetch("p1", Rarity.LIMITED, True)
    if not db.get_active_signals("p1"):
        db.record_news_signal(
            NewsSignal(
                player_slug="p1",
                confidence=0.6,
                catalyst_type=CatalystType.LINEUP_STARTER,
                horizon_days=7,
                summary="starter",
            )
        )


# --- MCP read server tools ---


def test_read_server_all_tools_and_main(tmp_path: Path, monkeypatch) -> None:
    cfg, db, audit, guardrails, broker = _setup(tmp_path)
    _seed_market(db)
    db.upsert_owned_card(
        OwnedCard(
            card_slug="own-1",
            asset_id="a1",
            player_slug="p1",
            player_name="P1",
            position=Position.MIDFIELDER,
            l5_avg=60,
            l15_avg=60,
        )
    )
    monkeypatch.setattr(read_server, "_deps", lambda: (cfg, db, broker))

    status = json.loads(read_server.get_system_status())
    assert status["mode"] == "paper"
    assert status["limits"]["max_budget_eur"] == 100.0

    sales = json.loads(read_server.search_recent_sales("p1", days=30, in_season=True))
    assert sales["sales_count"] == 6
    assert sales["latest_floor_eur"] == 4.8

    evaluated = json.loads(
        read_server.evaluate_market_candidate(
            card_slug="p1-card-new",
            player_slug="p1",
            ask_price_eur=2.0,
            floor_price_eur=4.8,
            rarity="limited",
            listing_type="single_sale_offer",
            in_season=True,
        )
    )
    assert "passed" in evaluated and evaluated["passed"] is True

    perf = json.loads(read_server.get_paper_performance())
    assert "summary" in perf
    audit_res = json.loads(read_server.get_inventory_audit())
    assert audit_res["mode"] == "paper"
    signals = json.loads(read_server.get_player_news_signals("p1"))
    assert len(signals) == 1
    lineups = json.loads(read_server.optimize_owned_lineups(rarity="limited"))
    assert lineups["owned_cards_count"] == 1

    called = {"ran": False}
    monkeypatch.setattr(read_server.mcp, "run", lambda transport="stdio": called.__setitem__("ran", True))
    read_server.main()
    assert called["ran"] is True


# --- MCP exec server tools ---


@pytest.mark.asyncio
async def test_exec_server_tools_and_main(tmp_path: Path, monkeypatch) -> None:
    cfg, db, audit, guardrails, broker = _setup(tmp_path)
    executor = _RecordingExecutor(db)
    monkeypatch.setattr(exec_server, "_build_runtime", lambda **kwargs: (cfg, db, audit, executor))

    recorded = json.loads(
        exec_server.record_news_signal(
            player_slug="p1",
            confidence=0.7,
            catalyst_type="lineup_starter",
            horizon_days=7,
            summary="starter",
            price_impact_pct=0.05,
        )
    )
    assert recorded["recorded"] is True
    assert len(db.get_active_signals("p1")) == 1

    accepted = json.loads(
        await exec_server.submit_trade_intent(
            action="BUY_OFFER",
            card_slug="card-1",
            player_slug="p1",
            price_eur=2.0,
            reason="mcp test",
            offer_id="SingleSaleOffer:1",
        )
    )
    assert accepted["status"] == "rejected"  # no fresh evidence yet

    _seed_market(db)
    accepted = json.loads(
        await exec_server.submit_trade_intent(
            action="BUY_OFFER",
            card_slug="card-1",
            player_slug="p1",
            price_eur=2.0,
            reason="mcp test",
            offer_id="SingleSaleOffer:1",
        )
    )
    assert accepted["status"] == "pending_approval"
    assert executor.intents

    db.save_trade_intent(
        TradeIntent(
            action=TradeAction.BUY_OFFER,
            card_slug="card-2",
            player_slug="p1",
            price_eur=2.0,
            market_median_eur=5.0,
            market_floor_eur=4.8,
            reason="pending",
        ),
        status="pending_approval",
        mode="approval",
    )
    pending = json.loads(exec_server.get_pending_approvals())
    assert len(pending["pending"]) == 1

    killed = json.loads(exec_server.trigger_kill_switch("test"))
    assert killed["kill_switch_active"] is True
    assert cfg.kill_switch_file.exists()

    called = {"ran": False}
    monkeypatch.setattr(exec_server.mcp, "run", lambda transport="stdio": called.__setitem__("ran", True))
    exec_server.main()
    assert called["ran"] is True


# --- CLI commands ---


def test_cli_stop_resume_pending_add_signal_and_report(tmp_path: Path, monkeypatch, capsys) -> None:
    cfg, db, audit, guardrails, broker = _setup(tmp_path)
    _patch(monkeypatch, cfg, db, audit, guardrails, broker, _RecordingExecutor(db))

    cli.main(["stop", "--reason", "test stop"])
    capsys.readouterr()
    assert cfg.kill_switch_file.exists()
    cli.main(["status"])
    status = json.loads(capsys.readouterr().out)
    assert status["kill_switch_active"] is True
    cli.main(["resume"])
    capsys.readouterr()
    assert not cfg.kill_switch_file.exists()

    signal_json = json.dumps(
        {
            "player_slug": "p1",
            "confidence": 0.7,
            "catalyst_type": "lineup_starter",
            "horizon_days": 7,
            "summary": "added via cli",
        }
    )
    cli.main(["add-signal", "--json", signal_json])
    added = json.loads(capsys.readouterr().out)
    assert added["player_slug"] == "p1"
    assert db.get_active_signals("p1")

    db.save_trade_intent(
        TradeIntent(
            action=TradeAction.BUY_OFFER,
            card_slug="card-p",
            player_slug="p1",
            price_eur=2.0,
            market_median_eur=5.0,
            market_floor_eur=4.8,
            reason="pending cli",
        ),
        status="pending_approval",
        mode="approval",
    )
    cli.main(["pending"])
    pending = json.loads(capsys.readouterr().out)
    assert len(pending["pending"]) == 1

    cli.main(["report", "daily"])
    report = json.loads(capsys.readouterr().out)
    assert Path(report["report_path"]).exists()

    cfg.webhook_url = "https://example.invalid/webhook"

    class _FakeWebhook:
        def __init__(self, url: str, kind: str) -> None:
            self.url = url

        async def send(self, title: str, body: str):
            return {"sent": True, "title": title}

    monkeypatch.setattr(cli, "WebhookNotifier", _FakeWebhook)
    cli.main(["report", "weekly", "--webhook"])
    weekly = json.loads(capsys.readouterr().out)
    assert weekly["webhook"]["sent"] is True


def test_cli_watch_scan_run_cycle_sync_and_demo_branches(tmp_path: Path, monkeypatch, capsys) -> None:
    cfg, db, audit, guardrails, broker = _setup(tmp_path)
    executor = _RecordingExecutor(db)
    _patch(monkeypatch, cfg, db, audit, guardrails, broker, executor)

    class _FakeWatcher:
        def __init__(self, cfg, db) -> None:
            pass

        async def subscribe_loop(self, **kwargs):
            return 3

    monkeypatch.setattr(cli, "ActionCableWatcher", _FakeWatcher)
    cli.main(["watch", "--max-events", "3"])
    watch_out = json.loads(capsys.readouterr().out)
    assert watch_out["watched_events"] == 3

    monkeypatch.setattr(cli, "SorareGraphQLClient", _EmptyMarketClient)
    cli.main(["scan", "--limit", "5"])
    scan_out = json.loads(capsys.readouterr().out)
    assert scan_out["scanned_limited"] == 0

    cli.main(["run-cycle", "--dry-run", "--limit", "5"])
    cycle_out = json.loads(capsys.readouterr().out)
    assert cycle_out["dry_run"] is True
    assert any(d["agent"] == "review" for d in cycle_out["decisions"])

    cli.main(["run-cycle", "--strategy", "maker", "--limit", "5"])
    cycle_maker = json.loads(capsys.readouterr().out)
    assert cycle_maker["strategy"] == "maker"

    async def fake_sync_prices(*args, **kwargs):
        return {"sales_recorded": 1}

    monkeypatch.setattr(cli, "sync_player_prices", fake_sync_prices)
    cli.main(["sync-prices", "--players", "p1", "--limit", "3"])
    assert json.loads(capsys.readouterr().out)["sales_recorded"] == 1

    async def fake_sync_squad(*args, **kwargs):
        return {"owned_cards_synced": 0, "competitions": []}

    monkeypatch.setattr(cli, "sync_owned_squad_and_gameweek", fake_sync_squad)
    cli.main(["sync-squad"])
    assert json.loads(capsys.readouterr().out)["owned_cards_synced"] == 0

    class _FakeProvider:
        def __init__(self, feeds) -> None:
            self.feeds = feeds

        async def fetch_context(self, players):
            return []

    monkeypatch.setattr(cli, "RSSContextProvider", _FakeProvider)
    cli.main(["sync-news", "--players", "p1", "--feeds", "https://example.invalid/rss"])
    news_out = json.loads(capsys.readouterr().out)
    assert news_out["fetched_items"] == 0

    cli.main(["paper-settle", "--offline"])
    settle_offline = json.loads(capsys.readouterr().out)
    assert settle_offline["open_checked"] == 0

    cli.main(["paper-settle"])
    settle_online = json.loads(capsys.readouterr().out)
    assert settle_online["open_checked"] == 0

    cli.main(["backtest"])
    backtest_both = json.loads(capsys.readouterr().out)
    assert backtest_both["strategy"] == "both"
    assert "taker" in backtest_both and "maker" in backtest_both

    cli.main(["demo-dryrun"])
    demo = json.loads(capsys.readouterr().out)
    assert Path(demo["report_path"]).exists()


def test_cli_bootstrap_and_collect_tracked_players(tmp_path: Path, monkeypatch, capsys) -> None:
    cfg, db, audit, guardrails, broker = _setup(tmp_path)
    # Add open position + owned card for tracked player collection coverage
    broker.submit_paper_buy(
        TradeIntent(
            action=TradeAction.BUY_OFFER,
            card_slug="c-open",
            player_slug="p-open",
            price_eur=2.0,
            market_median_eur=5.0,
            market_floor_eur=4.8,
            offer_id="SingleSaleOffer:x",
            reason="open",
        )
    )
    db.upsert_owned_card(
        OwnedCard(
            card_slug="own-2",
            asset_id="a2",
            player_slug="p-owned",
            player_name="Owned",
            position=Position.FORWARD,
        )
    )
    monkeypatch.setattr(cli.AgentConfig, "from_env", classmethod(lambda cls, env_file=None: cfg))
    runtime = cli._bootstrap(with_exec_client=True)
    assert runtime[0] is cfg and runtime[5].exec_client is not None
    assert "p-open" in cli._collect_tracked_players(db, cfg)
    assert "p-owned" in cli._collect_tracked_players(db, cfg)
    assert cli._collect_tracked_players(db, cfg, "explicit-a, explicit-b") == ["explicit-a", "explicit-b"]


def test_cli_scan_with_cheap_market_buys_and_lineup_check_branches(tmp_path: Path, monkeypatch, capsys) -> None:
    cfg, db, audit, guardrails, broker = _setup(tmp_path)
    executor = cli.OrderExecutor(cfg, db, guardrails, audit, broker)
    _patch(monkeypatch, cfg, db, audit, guardrails, broker, executor)

    class _CheapClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def execute(self, query: str, variables: dict | None = None, max_retries: int = 3):
            if "ConfigQuery" in query:
                return {
                    "config": {
                        "exchangeRate": {"id": "er", "rates": RATES},
                        "marketFeeRateBasisPoints": 500,
                    }
                }
            if "LiveSingleSaleOffers" in query:
                return {
                    "tokens": {
                        "liveSingleSaleOffers": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [
                                {
                                    "id": "SingleSaleOffer:cheap-cli",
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
                                    "id": "SingleSaleOffer:rival-cli",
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
                season = (variables or {}).get("seasonEligibility")
                prices = [5.0] * 6 if season == "IN_SEASON" else []
                return {
                    "tokens": {
                        "tokenPrices": [
                            {
                                "id": f"tp-{season}-{i}",
                                "date": (utc_now() - timedelta(days=1)).isoformat(),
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

    monkeypatch.setattr(cli, "SorareGraphQLClient", _CheapClient)
    cli.main(["scan", "--limit", "10"])
    out = json.loads(capsys.readouterr().out)
    assert out["scanned_limited"] == 2
    assert len(db.get_open_positions("paper")) == 1

    cli.main(["lineup-check"])
    lu_out = json.loads(capsys.readouterr().out)
    assert lu_out["owned_cards"] == 0

    # lineup-check with stored competition and owned cards covers the populated path
    from sorare_agent.models import CompetitionSpec

    db.save_competitions(
        [CompetitionSpec(leaderboard_id="lb-1", slug="limited-test", display_name="Limited Test")]
    )
    db.upsert_owned_card(
        OwnedCard(
            card_slug="gk-own",
            asset_id="a-gk",
            player_slug="gk-own",
            player_name="GK",
            position=Position.GOALKEEPER,
            l5_avg=60,
            l15_avg=60,
        )
    )
    cli.main(["lineup-check"])
    lu_out2 = json.loads(capsys.readouterr().out)
    assert lu_out2["owned_cards"] == 1


def test_read_server_evaluate_single_sale_and_empty_optimizer(tmp_path: Path, monkeypatch) -> None:
    cfg, db, _audit, _guard, broker = _setup(tmp_path)
    monkeypatch.setattr(read_server, "_deps", lambda: (cfg, db, broker))
    out = json.loads(
        read_server.evaluate_market_candidate(
            card_slug="x",
            player_slug="p-none",
            ask_price_eur=3.0,
            floor_price_eur=4.0,
        )
    )
    assert out["passed"] is False
    empty = json.loads(read_server.optimize_owned_lineups())
    assert empty["lineups"] == []
