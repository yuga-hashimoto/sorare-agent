"""Integration tests for RSS news provider, Sorare sync services, paper settlement, lineup-check, and approval flow."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from sorare_agent.api.graphql_client import SorareGraphQLClient
from sorare_agent.config import AgentConfig, ExecutionMode
from sorare_agent.context.rss_provider import RSSContextProvider
from sorare_agent.execution.executor import OrderExecutor
from sorare_agent.models import (
    CatalystType,
    CompetitionSpec,
    Rarity,
    TradeAction,
    TradeIntent,
)
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.safety.guardrails import HardGuardrails
from sorare_agent.services.sync import (
    approve_pending_intent,
    run_lineup_check,
    settle_paper_positions,
    sync_news_signals,
    sync_owned_squad_and_gameweek,
    sync_player_prices,
)
from sorare_agent.storage.db import Database
from sorare_agent.trading.paper_broker import PaperBroker

OFFICIAL_TEST_ETH_KEY = "0xa9405b77d085276e4b6e35cf494e83f0533d4751fc13e2fdceb6229330ef5146"
OFFICIAL_SOLANA_ADDR = "8ixw6XQW2tuZhc1xgbhh6bq6YvL5K5nXLsN9LjrzMrxq"


class _StaticSecrets:
    def __init__(self, data: dict[str, str]) -> None:
        self._data = data

    def get(self, key: str) -> str | None:
        return self._data.get(key)


@pytest.mark.asyncio
async def test_rss_and_atom_news_sync_classifies_and_deduplicates(tmp_path: Path) -> None:
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Football News</title>
      <item>
        <title>Takefusa Kubo returns to training and is fit to play this weekend</title>
        <description>Real Sociedad winger cleared after minor knock.</description>
        <link>https://news.example/kubo-fit</link>
      </item>
      <item>
        <title>Kaoru Mitoma ruled out with hamstring injury for three weeks</title>
        <description>Brighton confirm winger sidelined.</description>
        <link>https://news.example/mitoma-out</link>
      </item>
    </channel></rss>
    """
    atom_xml = """<?xml version="1.0" encoding="utf-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <title>Takefusa Kubo confirmed starter for Sunday derby</title>
        <summary>Manager names Kubo in starting XI.</summary>
        <link href="https://atom.example/kubo-start"/>
      </entry>
    </feed>
    """

    def handler(req: httpx.Request) -> httpx.Response:
        if "rss" in str(req.url):
            return httpx.Response(200, text=rss_xml)
        return httpx.Response(200, text=atom_xml)

    db = Database(tmp_path / "rss.db")
    audit = AuditLogger(db, tmp_path / "audit.jsonl")
    provider = RSSContextProvider(
        ["https://feeds.example/rss.xml", "https://feeds.example/atom.xml"],
        transport=httpx.MockTransport(handler),
    )

    res = await sync_news_signals(provider, db, audit, "paper", ["takefusa-kubo", "kaoru-mitoma"])
    assert res["fetched_items"] == 3
    assert res["signals_recorded"] == 3

    kubo_sigs = db.get_active_signals("takefusa-kubo")
    mitoma_sigs = db.get_active_signals("kaoru-mitoma")
    assert {s.catalyst_type for s in kubo_sigs} == {CatalystType.INJURY_RETURN, CatalystType.LINEUP_STARTER}
    assert mitoma_sigs[0].catalyst_type == CatalystType.INJURY_OUT
    assert mitoma_sigs[0].price_impact_pct < 0

    # Re-running same feeds overwrites same deterministic signal_id without duplicating rows
    await sync_news_signals(provider, db, audit, "paper", ["takefusa-kubo", "kaoru-mitoma"])
    assert len(db.get_active_signals("takefusa-kubo")) == 2


@pytest.mark.asyncio
async def test_sync_squad_prices_settle_and_lineup_check(tmp_path: Path) -> None:
    cfg = AgentConfig(
        mode=ExecutionMode.PAPER,
        db_path=tmp_path / "sync.db",
        audit_log_path=tmp_path / "audit.jsonl",
        reports_dir=tmp_path / "reports",
        kill_switch_file=tmp_path / "STOP",
    )
    db = Database(cfg.db_path)
    audit = AuditLogger(db, cfg.audit_log_path)
    guardrails = HardGuardrails(cfg, db, audit)
    broker = PaperBroker(cfg, db, guardrails, audit)

    def gql_handler(req: httpx.Request) -> httpx.Response:
        q = json.loads(req.content.decode("utf-8"))["query"]
        if "MyOwnedCards" in q:
            pos_list = [
                ("gk-1", "zion-suzuki", "Zion Suzuki", "Goalkeeper", 23, 58.0),
                ("def-1", "ko-itakura", "Ko Itakura", "Defender", 27, 56.0),
                ("mid-1", "takefusa-kubo", "Takefusa Kubo", "Midfielder", 25, 65.0),
                ("fwd-1", "ayase-ueda", "Ayase Ueda", "Forward", 26, 61.0),
                ("ext-1", "ao-tanaka", "Ao Tanaka", "Midfielder", 26, 52.0),
            ]
            return httpx.Response(
                200,
                json={
                    "data": {
                        "football": {
                            "allCards": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [
                                    {
                                        "slug": slug,
                                        "assetId": f"asset-{slug}",
                                        "rarityTyped": "limited",
                                        "seasonYear": 2026,
                                        "inSeasonEligible": True,
                                        "positionTyped": pos,
                                        "power": 1.05,
                                        "xp": 500,
                                        "grade": 2,
                                        "sealed": False,
                                        "player": {
                                            "slug": pslug,
                                            "displayName": pname,
                                            "age": age,
                                            "averageScore": avg,
                                            "nextClassicFixtureProjectedScore": avg + 2.0,
                                            "activeClub": {"slug": f"club-{slug}", "domesticLeague": {"slug": "laliga"}},
                                            "activeInjuries": [],
                                            "activeSuspensions": [],
                                            "nextGame": {"id": "g-1", "date": "2026-12-30T19:00:00Z"},
                                        },
                                    }
                                    for slug, pslug, pname, pos, age, avg in pos_list
                                ],
                            }
                        }
                    }
                },
            )
        if "UpcomingSo5Leaderboards" in q:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "so5": {
                            "upcomingLeaderboardsPaginated": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [
                                    {
                                        "id": "So5Leaderboard:1",
                                        "slug": "football-limited-all-star-gw500",
                                        "displayName": "Limited All-Star",
                                        "cutOffDate": "2026-12-30T15:00:00Z",
                                        "so5Fixture": {
                                            "slug": "gw-500",
                                            "gameWeek": 500,
                                            "startDate": "2026-12-30T15:00:00Z",
                                            "endDate": "2027-01-02T23:00:00Z",
                                            "cutOffDate": "2026-12-30T15:00:00Z",
                                            "aasmState": "opened",
                                        },
                                        "rules": {"rarities": ["limited"], "age": None, "leagues": [], "sameActiveClub": {"max": 3}},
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
                                    "id": f"tp-sync-{i}",
                                    "date": "2026-12-26T12:00:00Z",
                                    "amounts": {"eurCents": 1650 + i * 25},
                                    "card": {"slug": f"takefusa-kubo-2026-limited-{i}", "seasonYear": 2026},
                                }
                                for i in range(4)
                            ]
                        }
                    }
                },
            )
        if "PlayerFloor" in q:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "anyPlayer": {
                            "slug": "takefusa-kubo",
                            "lowestPriceAnyCard": {
                                "slug": "kubo-floor",
                                "inSeasonEligible": True,
                                "liveSingleSaleOffer": {
                                    "id": "SingleSaleOffer:live-floor",
                                    "receiverSide": {"amounts": {"eurCents": 1850}},
                                },
                            },
                        }
                    }
                },
            )
        if "LiveSingleSaleOffers" in q:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "tokens": {
                            "liveSingleSaleOffers": {
                                "nodes": [
                                    {
                                        "id": "SingleSaleOffer:live-floor",
                                        "receiverSide": {"amounts": {"eurCents": 1850}},
                                        "senderSide": {"anyCards": [{"rarityTyped": "limited", "slug": "kubo-floor"}]},
                                    }
                                ]
                            }
                        }
                    }
                },
            )
        return httpx.Response(200, json={"data": {}})

    client = SorareGraphQLClient(cfg, db=db, transport=httpx.MockTransport(gql_handler))

    squad_res = await sync_owned_squad_and_gameweek(client, db, Rarity.LIMITED)
    assert squad_res["owned_cards_synced"] == 5
    assert squad_res["gameweeks_synced"] == 1
    assert len(squad_res["competitions"]) == 1

    price_res = await sync_player_prices(client, db, ["takefusa-kubo"], Rarity.LIMITED)
    assert price_res["sales_recorded"] == 4

    # Open a paper position and settle it via live floor (€18.50 >= target €16.50)
    buy_intent = TradeIntent(
        action=TradeAction.BUY_OFFER,
        card_slug="takefusa-kubo-2026-limited-88",
        player_slug="takefusa-kubo",
        price_eur=12.0,
        market_median_eur=16.5,
        market_floor_eur=15.0,
        offer_id="SingleSaleOffer:x",
        reason="Test paper position",
    )
    broker.submit_paper_buy(buy_intent, target_exit_eur=16.5)
    settle_res = await settle_paper_positions(db, broker, cfg, client=client)
    assert len(settle_res["closed_events"]) == 1
    assert settle_res["closed_events"][0]["realized_pnl_eur"] > 0

    # Run lineup-check using synced squad & competition
    comps = [CompetitionSpec.model_validate(c) for c in squad_res["competitions"]]
    lu_res = await run_lineup_check(cfg, db, guardrails, audit, broker, competitions=comps)
    assert len(lu_res["lineups"]) == 1
    assert lu_res["lineups"][0]["captain_slug"] == "mid-1"
    assert Path(lu_res["report_path"]).exists()


@pytest.mark.asyncio
async def test_approval_flow_executes_signed_solana_accept_offer_only_with_exact_phrase(tmp_path: Path) -> None:
    cfg = AgentConfig(
        mode=ExecutionMode.APPROVAL,
        db_path=tmp_path / "approval.db",
        audit_log_path=tmp_path / "audit.jsonl",
        kill_switch_file=tmp_path / "STOP",
    )
    db = Database(cfg.db_path)
    audit = AuditLogger(db, cfg.audit_log_path)
    guardrails = HardGuardrails(cfg, db, audit)
    broker = PaperBroker(cfg, db, guardrails, audit)
    captured_approvals: list[dict] = []

    def exec_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        q = body["query"]
        if "ConfigQuery" in q:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "config": {
                            "exchangeRate": {
                                "id": "ExchangeRate:test-1",
                                "rates": {
                                    "eth": {
                                        "eur": 1456.26,
                                        "gbp": 1218.59,
                                        "sol": 26.3377,
                                        "usd": 1555.38,
                                    }
                                },
                            }
                        }
                    }
                },
            )
        if "PrepareAcceptOffer" in q:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "prepareAcceptOffer": {
                            "authorizations": [
                                {
                                    "fingerprint": "75c29086c8535042f74030ceef7be72d",
                                    "request": {
                                        "__typename": "SolanaBankTransferAuthorizationRequest",
                                        "authority": "C2C7r9XqyTUTQEgeEtuyxsjdTRQ88Hn5sFRdTzmhmPTz",
                                        "amount": "25000000",
                                        "bankProgramAddress": "8JbCYE7Zobe45cbbHZYKF87bbJQ54oCowuAbB9QzSUxh",
                                        "expirationTimestamp": 1763476014,
                                        "feeAmount": "0",
                                        "nonce": "2",
                                        "originator": "Dv8A8XKBz5QARFKZ5Kewdk8myCDcne9wiD7ULTanHKU",
                                        "receiverAddress": "2kW2HNBKLtvexM8mTX4r5UqT1Hsn1k5XTvYxq9LfzD1g",
                                        "senderAddress": OFFICIAL_SOLANA_ADDR,
                                    },
                                }
                            ],
                            "errors": [],
                        }
                    }
                },
            )
        if "AcceptOffer" in q:
            captured_approvals.extend(body["variables"]["input"]["approvals"])
            return httpx.Response(
                200,
                json={"data": {"acceptOffer": {"tokenOffer": {"id": "SingleSaleOffer:accepted-1"}, "errors": []}}},
            )
        return httpx.Response(200, json={"data": {}})

    secrets = _StaticSecrets({"SORARE_ETH_PRIVATE_KEY": OFFICIAL_TEST_ETH_KEY})
    exec_client = SorareGraphQLClient(
        cfg, secrets=secrets, db=db, use_exec_credentials=True, transport=httpx.MockTransport(exec_handler)
    )
    executor = OrderExecutor(cfg, db, guardrails, audit, broker, secrets=secrets, exec_client=exec_client)

    intent = TradeIntent(
        action=TradeAction.BUY_OFFER,
        card_slug="kubo-2026-limited-1",
        asset_id="0x123",
        player_slug="takefusa-kubo",
        price_eur=14.0,
        market_median_eur=17.5,
        market_floor_eur=16.0,
        offer_id="SingleSaleOffer:target-1",
        reason="Approval mode test buy",
    )

    # 1. Stage intent without human approval -> must NOT execute
    staged = await executor.process_intent(intent, human_approved=False)
    assert staged["executed"] is False
    assert staged["status"] == "pending_approval"

    # 2. Wrong confirmation phrase -> rejected
    bad = await approve_pending_intent(intent.intent_id, "YES", cfg, db, executor, audit)
    assert bad["executed"] is False
    assert bad["status"] == "rejected"

    # 3. Exact confirmation phrase -> signs Solana Bank authorization & executes acceptOffer
    ok = await approve_pending_intent(intent.intent_id, f"APPROVE:{intent.intent_id}", cfg, db, executor, audit)
    assert ok["executed"] is True
    assert ok["status"] == "executed_live"
    assert ok["external_id"] == "SingleSaleOffer:accepted-1"
    assert (
        captured_approvals[0]["solanaBankTransferApproval"]["signature"]
        == "4dEdXR9D5Pp6QEdQX5uHRYPouWUqZPmRUoSsTjgxXt2FuzN4X5NsvTNAEDoofjgWshg4jisDaxhFEpy5Q97EsLxA"
    )
