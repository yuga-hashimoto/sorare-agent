"""E2E dry-run tests with mocked GraphQL + ActionCable responses (zero real credentials required)."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from sorare_agent.api.actioncable import ActionCableWatcher
from sorare_agent.api.graphql_client import SorareGraphQLClient
from sorare_agent.api.queries import (
    LIVE_SINGLE_SALE_OFFERS_QUERY,
    PLAYER_TOKEN_PRICES_QUERY,
)
from sorare_agent.config import AgentConfig, ExecutionMode
from sorare_agent.execution.executor import OrderExecutor
from sorare_agent.gameplay.optimizer import find_upgrade_targets, optimize_lineups
from sorare_agent.gameplay.submitter import LineupSubmitter
from sorare_agent.models import (
    SECONDARY_DEAL_TYPE,
    CatalystType,
    CompetitionSpec,
    MarketListing,
    NewsSignal,
    OwnedCard,
    Position,
    Rarity,
    SaleRecord,
    SupportedCurrency,
    TradeAction,
    TradeIntent,
    utc_now,
)
from sorare_agent.reporting.markdown import render_performance_report
from sorare_agent.reporting.notifier import LocalMarkdownNotifier
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.safety.guardrails import HardGuardrails
from sorare_agent.storage.db import Database
from sorare_agent.trading.inventory import audit_inventory
from sorare_agent.trading.paper_broker import PaperBroker
from sorare_agent.trading.valuation import build_buy_intent, evaluate_listing


@pytest.mark.asyncio
async def test_e2e_mocked_graphql_actioncable_paper_cycle(tmp_path: Path) -> None:
    cfg = AgentConfig(
        mode=ExecutionMode.PAPER,
        db_path=tmp_path / "e2e.db",
        audit_log_path=tmp_path / "audit.jsonl",
        reports_dir=tmp_path / "reports",
        kill_switch_file=tmp_path / "STOP",
    )
    db = Database(cfg.db_path)
    audit = AuditLogger(db, cfg.audit_log_path)
    guardrails = HardGuardrails(cfg, db, audit)
    broker = PaperBroker(cfg, db, guardrails, audit)
    executor = OrderExecutor(cfg, db, guardrails, audit, broker)

    now = utc_now()
    call_count = {"offers": 0}

    def mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        q = body["query"]
        if "LiveSingleSaleOffers" in q:
            call_count["offers"] += 1
            if call_count["offers"] == 1:
                # Verify 429 Retry-After backoff works smoothly
                return httpx.Response(429, headers={"Retry-After": "0.01"})
            return httpx.Response(
                200,
                json={
                    "data": {
                        "tokens": {
                            "liveSingleSaleOffers": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [
                                    {
                                        "id": "SingleSaleOffer:mock-001",
                                        "status": "opened",
                                        "receiverSide": {
                                            "amounts": {"eurCents": 1250, "referenceCurrency": "EUR"}
                                        },
                                        "senderSide": {
                                            "anyCards": [
                                                {
                                                    "assetId": "0xmockasset1",
                                                    "slug": "takefusa-kubo-2026-limited-77",
                                                    "rarityTyped": "limited",
                                                    "seasonYear": 2026,
                                                    "inSeasonEligible": True,
                                                    "anyPositions": ["Midfielder"],
                                                    "anyPlayer": {
                                                        "slug": "takefusa-kubo",
                                                        "displayName": "Takefusa Kubo",
                                                    },
                                                    "anyTeam": {"slug": "real-sociedad", "name": "Real Sociedad"},
                                                }
                                            ]
                                        },
                                    }
                                ],
                            }
                        }
                    }
                },
            )
        if "PlayerTokenPrices" in q:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "tokens": {
                            "tokenPrices": [
                                {
                                    "id": f"tp-{i}",
                                    "date": (now - timedelta(days=i + 1)).isoformat(),
                                    "amounts": {"eurCents": 1680 + (i % 3) * 20, "referenceCurrency": "EUR"},
                                    "card": {"slug": f"takefusa-kubo-2026-limited-{i}", "seasonYear": 2026},
                                }
                                for i in range(8)
                            ]
                        }
                    }
                },
            )
        return httpx.Response(200, json={"data": {}})

    async def no_sleep(_: float) -> None:
        return None

    client = SorareGraphQLClient(cfg, db=db, transport=httpx.MockTransport(mock_handler), sleep_fn=no_sleep)

    # 1. Mocked GraphQL ingestion (including 429 retry)
    offers_data = await client.execute(LIVE_SINGLE_SALE_OFFERS_QUERY, {"first": 10, "sport": "FOOTBALL"})
    assert call_count["offers"] == 2
    offer_node = offers_data["tokens"]["liveSingleSaleOffers"]["nodes"][0]
    card_node = offer_node["senderSide"]["anyCards"][0]

    prices_data = await client.execute(
        PLAYER_TOKEN_PRICES_QUERY,
        {"playerSlug": "takefusa-kubo", "rarity": "limited", "first": 10},
    )
    for tp in prices_data["tokens"]["tokenPrices"]:
        db.record_sale(
            SaleRecord(
                sale_id=tp["id"],
                player_slug="takefusa-kubo",
                card_slug=tp["card"]["slug"],
                rarity=Rarity.LIMITED,
                price_eur=tp["amounts"]["eurCents"] / 100.0,
                currency=SupportedCurrency.EUR,
                deal_type=SECONDARY_DEAL_TYPE,
                in_season=True,
                sold_at=now - timedelta(days=2),
            )
        )

    # 2. Mocked ActionCable ingestion & duplicate event deduplication
    watcher = ActionCableWatcher(cfg, db)
    assert watcher.process_raw_frame(json.dumps({"type": "welcome"}), "OnAnyCardUpdated") is None
    assert watcher.process_raw_frame(json.dumps({"type": "ping", "message": 12345}), "OnAnyCardUpdated") is None
    ac_frame = json.dumps(
        {
            "identifier": '{"channel":"GraphqlChannel"}',
            "message": {
                "result": {
                    "data": {
                        "anyCardWasUpdated": {
                            "eventType": "offer_event_opened",
                            "card": {"assetId": "0xmockasset1", "slug": card_node["slug"], "rarityTyped": "limited"},
                        }
                    }
                }
            },
        }
    )
    ev1 = watcher.process_raw_frame(ac_frame, "OnAnyCardUpdated")
    ev2 = watcher.process_raw_frame(ac_frame, "OnAnyCardUpdated")  # exact duplicate
    assert ev1 is not None and ev1["card_slug"] == "takefusa-kubo-2026-limited-77"
    assert ev2 is None  # deduplicated

    # 3. Record structured LLM NewsSignal & evaluate listing
    sig = NewsSignal(
        player_slug="takefusa-kubo",
        confidence=0.85,
        catalyst_type=CatalystType.LINEUP_STARTER,
        horizon_days=7,
        price_impact_pct=0.08,
        score_impact_pts=5.0,
        summary="Confirmed starter for favorable home match",
    )
    db.record_news_signal(sig)

    listing = MarketListing(
        listing_id=offer_node["id"],
        listing_type="single_sale_offer",
        card_slug=card_node["slug"],
        asset_id=card_node["assetId"],
        player_slug="takefusa-kubo",
        player_name="Takefusa Kubo",
        club_slug="real-sociedad",
        league_slug="laliga",
        position=Position.MIDFIELDER,
        rarity=Rarity.LIMITED,
        ask_price_eur=offer_node["receiverSide"]["amounts"]["eurCents"] / 100.0,
        floor_price_eur=16.50,
    )
    db.record_listing(listing)

    val = evaluate_listing(
        listing,
        db.get_recent_sales("takefusa-kubo", Rarity.LIMITED, in_season=True),
        cfg,
        db.get_active_signals("takefusa-kubo"),
    )
    assert val.passed is True

    # 4. Execute in MODE=paper -> filled virtually (never touches live mutations)
    intent = build_buy_intent(listing, val, "E2E mocked undervalued Kubo")
    exec_res = await executor.process_intent(intent, actor="e2e-test")
    assert exec_res["executed"] is True
    assert exec_res["status"] == "filled"

    # 5. List for sale, then fill only on a later observed secondary sale at/above list price
    listing_res = broker.submit_paper_listing(
        TradeIntent(
            action=TradeAction.LIST_FOR_SALE,
            card_slug=listing.card_slug,
            player_slug="takefusa-kubo",
            price_eur=16.5,
            market_median_eur=16.5,
            market_floor_eur=16.2,
            position_id=exec_res["position_id"],
            reason="E2E observed sale exit",
        )
    )
    assert listing_res["executed"] is True
    observed = SaleRecord(
        sale_id="e2e-observed-exit",
        player_slug="takefusa-kubo",
        card_slug="other-kubo-card",
        rarity=Rarity.LIMITED,
        price_eur=16.6,
        deal_type=SECONDARY_DEAL_TYPE,
        in_season=True,
        sold_at=now + timedelta(days=2),
    )
    db.record_sale(observed)
    closed = broker.mark_and_settle({"takefusa-kubo": 18.50}, as_of=now + timedelta(days=5))
    assert len(closed) == 1
    assert closed[0]["realized_pnl_eur"] > 0

    perf = broker.performance_summary()
    assert perf["closed_trades"] == 1
    assert perf["win_rate"] == 1.0
    assert perf["realized_pnl_eur"] > 0

    # 6. Lineup optimization, +1 upgrade recommendation, safe paper fallback submit, & Markdown report
    squad = [
        OwnedCard(card_slug="gk-1", asset_id="a1", player_slug="p-gk", player_name="GK", position=Position.GOALKEEPER, l5_avg=58, l15_avg=55),
        OwnedCard(card_slug="def-1", asset_id="a2", player_slug="p-def", player_name="DEF", position=Position.DEFENDER, l5_avg=55, l15_avg=54),
        OwnedCard(card_slug="mid-1", asset_id="a3", player_slug="p-mid", player_name="MID", position=Position.MIDFIELDER, l5_avg=56, l15_avg=55),
        OwnedCard(card_slug="fwd-1", asset_id="a4", player_slug="p-fwd", player_name="FWD", position=Position.FORWARD, l5_avg=60, l15_avg=58),
        OwnedCard(card_slug="ext-1", asset_id="a5", player_slug="p-ext", player_name="EXT", position=Position.MIDFIELDER, l5_avg=40, l15_avg=42),
    ]
    comp = CompetitionSpec(leaderboard_id="lb-1", slug="limited-allstar", display_name="Limited All-Star")
    lineups = optimize_lineups(squad, [comp], [sig])
    assert len(lineups) == 1

    upgrades = find_upgrade_targets(squad, [comp], [(listing, 68.0)], max_trade_eur=cfg.max_trade_eur, signals=[sig])
    assert len(upgrades) == 1 and upgrades[0].candidate_player_slug == "takefusa-kubo"

    submitter = LineupSubmitter(cfg, guardrails, audit, client=None)
    sub_res = await submitter.submit_lineups(lineups)
    assert sub_res["submitted"] is False
    assert sub_res["fallback"] is True

    inv = audit_inventory(cfg, db)
    report_md = render_performance_report("weekly", cfg, perf, inv, lineups=lineups, upgrades=upgrades)
    saved_path = await LocalMarkdownNotifier(cfg.reports_dir).send("e2e_weekly", report_md)
    assert Path(saved_path).exists()
    assert "Takefusa Kubo" in Path(saved_path).read_text(encoding="utf-8") or "takefusa-kubo" in Path(saved_path).read_text(encoding="utf-8")
