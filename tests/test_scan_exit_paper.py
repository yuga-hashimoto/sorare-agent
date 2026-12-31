"""Tests for bounded scan pipeline, valuation evidence freshness, exits, and paper realism."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from sorare_agent.agents.exit import ExitAgent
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
from sorare_agent.trading.exit import plan_exit
from sorare_agent.trading.paper_broker import PaperBroker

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


def _offer_node(offer_id: str, player: str, price_eur: float) -> dict:
    return {
        "id": offer_id,
        "receiverSide": {"amounts": {"eurCents": round(price_eur * 100), "referenceCurrency": "EUR"}},
        "senderSide": {
            "anyCards": [
                {
                    "assetId": f"asset-{offer_id}",
                    "slug": f"{player}-2026-limited-{offer_id}",
                    "rarityTyped": "limited",
                    "seasonYear": 2026,
                    "inSeasonEligible": True,
                    "anyPlayer": {"slug": player, "displayName": player.title()},
                    "anyTeam": {"slug": "club-a", "name": "Club A"},
                }
            ]
        },
    }


class _MarketClient:
    def __init__(self, offers_pages: list[list[dict]], sales: list[float] | None = None) -> None:
        self.offers_pages = offers_pages
        self.sales = sales if sales is not None else [5.0] * 6
        self.calls: list[tuple[str, dict]] = []

    async def execute(self, query: str, variables: dict | None = None, max_retries: int = 3):
        variables = dict(variables or {})
        self.calls.append((query, variables))
        if "ConfigQuery" in query:
            return {
                "config": {
                    "exchangeRate": {"id": "er", "rates": RATES},
                    "marketFeeRateBasisPoints": 500,
                }
            }
        if "LiveSingleSaleOffers" in query:
            idx = int(variables.get("before") or 0)
            nodes = self.offers_pages[idx] if idx < len(self.offers_pages) else []
            has_previous = idx + 1 < len(self.offers_pages)
            return {
                "tokens": {
                    "liveSingleSaleOffers": {
                        "pageInfo": {
                            "hasNextPage": False,
                            "hasPreviousPage": has_previous,
                            "startCursor": str(idx + 1) if has_previous else None,
                            "endCursor": None,
                        },
                        "nodes": nodes,
                    }
                }
            }
        if "PlayerTokenPrices" in query:
            season = variables.get("seasonEligibility")
            now = utc_now()
            prices = self.sales if season == "IN_SEASON" else []
            return {
                "tokens": {
                    "tokenPrices": [
                        {
                            "id": f"tp-{variables.get('playerSlug')}-{season}-{i}",
                            "date": (now - timedelta(days=1 + i * 0.1)).isoformat(),
                            "amounts": {"eurCents": round(p * 100), "referenceCurrency": "EUR"},
                            "card": {
                                "slug": f"{variables.get('playerSlug')}-2026-limited-{i}",
                                "inSeasonEligible": season == "IN_SEASON",
                            },
                            "deal": {"__typename": "TokenOffer", "type": "SINGLE_SALE_OFFER"},
                        }
                        for i, p in enumerate(prices)
                    ]
                }
            }
        if "PlayerFloor" in query:
            return {
                "anyPlayer": {
                    "slug": variables.get("playerSlug"),
                    "lowestPriceAnyCard": {
                        "slug": f"{variables.get('playerSlug')}-floor",
                        "inSeasonEligible": bool(variables.get("inSeason")),
                        "liveSingleSaleOffer": {
                            "id": f"SingleSaleOffer:floor-{variables.get('playerSlug')}",
                            "receiverSide": {
                                "amounts": {"eurCents": round(self.sales[0] * 98), "referenceCurrency": "EUR"}
                            },
                        },
                    },
                }
            }
        return {}

    def evidence_calls(self) -> int:
        return sum(1 for q, _ in self.calls if "PlayerTokenPrices" in q or "PlayerFloor" in q)


@pytest.mark.asyncio
async def test_scan_pages_offers_group_fetches_and_buys_only_genuinely_cheap_card(tmp_path: Path) -> None:
    cfg, db, *_rest, executor = _setup(tmp_path, scan_max_pages=2)
    cheap = _offer_node("cheap", "p-cheap", 2.0)
    rival = _offer_node("rival", "p-cheap", 4.9)
    fair = _offer_node("fair", "p-fair", 4.9)
    client = _MarketClient([[cheap], [rival, fair]])

    res = await run_scan_pipeline(client, db, cfg, executor, limit=10)  # type: ignore[arg-type]
    assert res["scanned_limited"] == 3
    assert res["passed_ev_candidates"] == 1
    assert len(db.get_open_positions("paper")) == 1
    pos = db.get_open_positions("paper")[0]
    assert pos["player_slug"] == "p-cheap"
    # bounded pagination: two pages only
    offer_calls = [v for q, v in client.calls if "LiveSingleSaleOffers" in q]
    assert len(offer_calls) == 2
    assert all("first" not in v and "after" not in v and v.get("last") for v in offer_calls)
    assert offer_calls[0].get("before") is None
    assert offer_calls[1].get("before") == "1"
    # evidence fetched per (player, season class), not per listing
    tp_calls = [v for q, v in client.calls if "PlayerTokenPrices" in q]
    assert len(tp_calls) == 2  # one player group (IN_SEASON + CLASSIC in pipeline helper)
    assert all("from" in v for v in tp_calls)
    # A single tokenPrices root field per request (never repeated in same query)
    assert all(q.count("tokenPrices(") == 1 for q, _ in client.calls if "PlayerTokenPrices" in q)


@pytest.mark.asyncio
async def test_scan_fair_value_card_does_not_buy(tmp_path: Path) -> None:
    cfg, db, *_rest, executor = _setup(tmp_path)
    fair = _offer_node("fair", "p-fair", 4.9)
    rival = _offer_node("rival", "p-fair", 4.9)
    client = _MarketClient([[fair, rival]], sales=[5.0] * 6)
    res = await run_scan_pipeline(client, db, cfg, executor, limit=10)  # type: ignore[arg-type]
    assert res["passed_ev_candidates"] == 0
    assert db.get_open_positions("paper") == []


@pytest.mark.asyncio
async def test_scan_buys_when_cheap_listing_is_itself_the_reported_floor(tmp_path: Path) -> None:
    cfg, db, *_rest, executor = _setup(tmp_path)
    cheap = _offer_node("cheap", "p-cheap", 2.0)

    class _SelfFloorClient(_MarketClient):
        async def execute(self, query: str, variables: dict | None = None, max_retries: int = 3):
            result = await super().execute(query, variables, max_retries)
            if "PlayerFloor" in query:
                result["anyPlayer"]["lowestPriceAnyCard"]["liveSingleSaleOffer"]["id"] = "cheap"
            return result

    client = _SelfFloorClient([[cheap]], sales=[5.0] * 6)
    res = await run_scan_pipeline(client, db, cfg, executor, limit=10)  # type: ignore[arg-type]
    # Own-floor with no determinable rival floor must be rejected
    assert res["passed_ev_candidates"] == 0
    assert db.get_open_positions("paper") == []


@pytest.mark.asyncio
async def test_scan_uses_freshness_ttl_and_request_budget(tmp_path: Path) -> None:
    cfg, db, *_rest, executor = _setup(tmp_path, max_evidence_age_hours=72.0, scan_request_budget=2)
    nodes = [_offer_node(f"o{i}", f"p{i}", 2.0 + i) for i in range(6)]
    client = _MarketClient([nodes], sales=[5.0] * 6)
    await run_scan_pipeline(client, db, cfg, executor, limit=10)  # type: ignore[arg-type]
    # 6 groups * 2 calls would be 12; budget caps at 2 evidence requests
    assert client.evidence_calls() == 2

    # Fresh DB evidence means a second pass makes no new evidence API calls
    cfg2, db2, *_rest2, executor2 = _setup(tmp_path / "fresh", max_evidence_age_hours=72.0)
    one_node = _offer_node("o1", "p1", 2.0)
    rival = _offer_node("o2", "p1", 4.9)
    client2 = _MarketClient([[one_node, rival]], sales=[5.0] * 6)
    await run_scan_pipeline(client2, db2, cfg2, executor2, limit=10)  # type: ignore[arg-type]
    first_calls = client2.evidence_calls()
    assert first_calls == 2
    await run_scan_pipeline(client2, db2, cfg2, executor2, limit=10)  # type: ignore[arg-type]
    assert client2.evidence_calls() == first_calls


def _make_position(broker: PaperBroker, *, entry: float = 5.0, target: float = 6.0, player: str = "p1", card: str = "c1") -> dict:
    intent = TradeIntent(
        action=TradeAction.BUY_OFFER,
        card_slug=card,
        player_slug=player,
        club_slug="club-a",
        league_slug="laliga",
        price_eur=entry,
        market_median_eur=target,
        market_floor_eur=entry,
        offer_id=f"SingleSaleOffer:{card}",
        reason="test buy",
    )
    res = broker.submit_paper_buy(intent, target_exit_eur=target)
    assert res["executed"] is True
    return res


def _record_sales(db: Database, prices: list[float], *, player: str = "p1", days_ago: float = 1.0) -> None:
    for i, price in enumerate(prices):
        db.record_sale(
            SaleRecord(
                sale_id=f"sale-{player}-{price}-{i}-{days_ago}",
                player_slug=player,
                card_slug=f"{player}-card-{i}",
                rarity=Rarity.LIMITED,
                price_eur=price,
                deal_type=SECONDARY_DEAL_TYPE,
                in_season=True,
                sold_at=utc_now() - timedelta(days=days_ago + i * 0.01),
            )
        )


def test_exit_plan_reprices_stop_loss_max_holding_and_guards_mislisting(tmp_path: Path) -> None:
    cfg, db, *_ = _setup(tmp_path)
    now = utc_now()
    _record_sales(db, [6.0] * 6)
    sales = db.get_recent_sales("p1", Rarity.LIMITED, in_season=True)
    position = {
        "position_id": "pos-1",
        "card_slug": "c1",
        "player_slug": "p1",
        "rarity": "limited",
        "entry_price_eur": 5.0,
        "target_exit_eur": 6.0,
        "current_floor_eur": 5.8,
        "opened_at": (now - timedelta(days=8)).isoformat(),
        "in_season": 1,
        "sellable_after": None,
    }
    plan = plan_exit(position, config=cfg, recent_sales=sales, floor_eur=5.8, now=now)
    assert plan.action == "LIST_FOR_SALE"
    assert plan.should_list is True
    assert plan.target_price_eur == pytest.approx(5.7, abs=0.05)  # 6.0 * (1 - 0.05) reprice
    # Mislisting guard always respected
    assert plan.target_price_eur >= max(plan.median_sale_eur * 0.80, 5.8 * 0.85) - 0.01

    stopped = plan_exit(
        dict(position, current_floor_eur=3.0, opened_at=now.isoformat()),
        config=cfg,
        recent_sales=sales,
        floor_eur=3.0,
        now=now,
    )
    assert stopped.should_list is True
    assert "stop" in stopped.reason.lower()
    assert stopped.target_price_eur >= max(plan.median_sale_eur * 0.80, 3.0 * 0.85) - 0.01

    aged = plan_exit(
        dict(position, opened_at=(now - timedelta(days=30)).isoformat()),
        config=cfg,
        recent_sales=sales,
        floor_eur=5.8,
        now=now,
    )
    assert aged.should_list is True
    assert "holding" in aged.reason.lower() or "max" in aged.reason.lower()


@pytest.mark.asyncio
async def test_exit_agent_lists_once_respects_sellable_after_and_approval_stages_only(tmp_path: Path) -> None:
    cfg, db, audit, guardrails, broker, executor = _setup(tmp_path)
    _record_sales(db, [6.0] * 6)
    _make_position(broker, player="p1", card="c1")

    agent = ExitAgent(cfg, db, executor)
    res1 = await agent.run(cycle_id="cycle-1")
    res2 = await agent.run(cycle_id="cycle-2")
    assert res1["decisions"]
    with db.connect() as conn:
        active = conn.execute("SELECT * FROM paper_listings WHERE status = 'active'").fetchall()
    assert len(active) == 1
    assert len(res2["decisions"]) == 1

    # Discount-credit purchase cannot be listed until sellable_after
    locked_intent = TradeIntent(
        action=TradeAction.BUY_OFFER,
        card_slug="c-locked",
        player_slug="p1",
        price_eur=3.0,
        market_median_eur=6.0,
        market_floor_eur=5.5,
        bought_with_discount_credits=True,
        offer_id="SingleSaleOffer:locked",
        reason="locked buy",
    )
    buy_res = broker.submit_paper_buy(locked_intent, target_exit_eur=6.0)
    assert buy_res["executed"] is True
    with db.connect() as conn:
        pos = dict(conn.execute("SELECT * FROM positions WHERE position_id = ?", (buy_res["position_id"],)).fetchone())
    assert pos["sellable_after"] is not None
    locked_res = await agent.run(cycle_id="cycle-3")
    locked_decisions = [d for d in locked_res["decisions"] if d["card_slug"] == "c-locked"]
    assert locked_decisions and locked_decisions[0]["action"] == "HOLD"
    with db.connect() as conn:
        locked_listing = conn.execute(
            "SELECT COUNT(*) FROM paper_listings WHERE card_slug = 'c-locked'"
        ).fetchone()[0]
    assert locked_listing == 0

    # Approval mode stages LIST_FOR_SALE intents only
    cfg_a, db_a, audit_a, guard_a, broker_a, exec_a = _setup(tmp_path / "approval", mode=ExecutionMode.APPROVAL)
    _record_sales(db_a, [6.0] * 6)
    now = utc_now().isoformat()
    with db_a.connect() as conn:
        conn.execute(
            """
            INSERT INTO positions (
                position_id, mode, card_slug, player_slug, club_slug, league_slug, rarity,
                entry_price_eur, entry_fee_eur, target_exit_eur, current_floor_eur, status,
                opened_at, in_season
            ) VALUES ('apos', 'approval', 'acard', 'p1', 'club-a', 'laliga', 'limited',
                      5.0, 0.05, 6.0, 5.8, 'open', ?, 1)
            """,
            (now,),
        )
    res_a = await ExitAgent(cfg_a, db_a, exec_a).run(cycle_id="approval-cycle")
    assert any(d["action"] == "LIST_FOR_SALE" for d in res_a["decisions"])
    with db_a.connect() as conn:
        pending = conn.execute(
            "SELECT * FROM trade_intents WHERE action = 'LIST_FOR_SALE' AND status = 'pending_approval'"
        ).fetchall()
    assert len(pending) == 1


def test_paper_exit_fills_only_on_later_observed_sale_and_one_sale_per_position(tmp_path: Path) -> None:
    cfg, db, audit, guardrails, broker, executor = _setup(tmp_path)
    _record_sales(db, [6.0] * 6)
    _make_position(broker, entry=4.0, target=5.5, player="p1", card="c-a")
    _make_position(broker, entry=4.0, target=5.5, player="p1", card="c-b")

    import asyncio

    asyncio.run(ExitAgent(cfg, db, executor).run(cycle_id="exits"))
    now = utc_now()

    # Floor rises far above target but no observed sale yet: must NOT instant-fill
    broker.mark_and_settle({("p1", "limited", True): 100.0}, as_of=now + timedelta(minutes=1))
    assert len(db.get_open_positions("paper")) == 2

    # A sale before the paper listing cannot fill
    db.record_sale(
        SaleRecord(
            sale_id="pre-listing-sale",
            player_slug="p1",
            card_slug="other-card",
            rarity=Rarity.LIMITED,
            price_eur=99.0,
            deal_type="SINGLE_SALE_OFFER",
            in_season=True,
            sold_at=now - timedelta(days=1),
        )
    )
    broker.mark_and_settle({}, as_of=now + timedelta(minutes=2))
    assert len(db.get_open_positions("paper")) == 2

    # Sale after listing at/above list price fills exactly one position
    db.record_sale(
        SaleRecord(
            sale_id="post-listing-sale",
            player_slug="p1",
            card_slug="other-card-2",
            rarity=Rarity.LIMITED,
            price_eur=5.6,
            deal_type="SINGLE_SALE_OFFER",
            in_season=True,
            sold_at=now + timedelta(minutes=3),
        )
    )
    broker.mark_and_settle({}, as_of=now + timedelta(minutes=4))
    assert len(db.get_open_positions("paper")) == 1


def test_forced_exit_uses_conservative_price_without_observed_sale(tmp_path: Path) -> None:
    cfg, db, audit, guardrails, broker, executor = _setup(tmp_path)
    _record_sales(db, [6.0] * 6)
    _make_position(broker, entry=5.0, target=6.0, player="p1", card="c-force")
    broker.mark_and_settle({("p1", "limited", True): 3.0}, as_of=utc_now() + timedelta(days=1))
    assert db.get_open_positions("paper") == []
    closed = db.get_closed_positions("paper")
    assert closed[0]["exit_price_eur"] == pytest.approx(3.0 * 0.97, abs=0.02)
