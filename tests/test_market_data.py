"""Tests for season classes, SQLite migrations, verified query shapes, synced competitions, and errors."""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from sorare_agent.api.graphql_client import SorareAPIError
from sorare_agent.api.queries import (
    PLAYER_FLOOR_QUERY,
    PLAYER_TOKEN_PRICES_QUERY,
    UPCOMING_SO5_LEADERBOARDS_QUERY,
)
from sorare_agent.config import AgentConfig, ExecutionMode
from sorare_agent.models import (
    SECONDARY_DEAL_TYPE,
    Rarity,
    SaleRecord,
    SupportedCurrency,
    utc_now,
)
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.safety.guardrails import HardGuardrails
from sorare_agent.services.sync import (
    run_lineup_check,
    settle_paper_positions,
    sync_owned_squad_and_gameweek,
    sync_player_prices,
)
from sorare_agent.storage.db import SCHEMA_PATH, Database
from sorare_agent.trading.paper_broker import PaperBroker

RATES = {"eth": {"eur": 1456.26, "gbp": 1218.59, "sol": 26.3377, "usd": 1555.38}}


def _setup(tmp_path: Path, **kwargs):
    cfg = AgentConfig(
        mode=kwargs.pop("mode", ExecutionMode.PAPER),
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


def _sale(sale_id: str, *, deal_type: str = "TokenOffer", in_season: bool | None = True, price: float = 10.0) -> SaleRecord:
    return SaleRecord(
        sale_id=sale_id,
        player_slug="p1",
        card_slug=f"card-{sale_id}",
        rarity=Rarity.LIMITED,
        price_eur=price,
        currency=SupportedCurrency.EUR,
        deal_type=deal_type,
        in_season=in_season,
        sold_at=utc_now() - timedelta(days=1),
    )


def test_secondary_sales_only_and_season_class_filter(tmp_path: Path) -> None:
    _, db, *_ = _setup(tmp_path)
    db.record_sale(_sale("secondary-in", deal_type="SINGLE_SALE_OFFER", in_season=True))
    db.record_sale(_sale("buy-in", deal_type="SINGLE_BUY_OFFER", in_season=True))
    db.record_sale(_sale("ambiguous-in", deal_type="TokenOffer", in_season=True))
    db.record_sale(_sale("primary-in", deal_type="TokenPrimaryOffer", in_season=True))
    db.record_sale(_sale("unknown-in", deal_type="SomeOtherDeal", in_season=True))
    db.record_sale(_sale("secondary-classic", deal_type="SINGLE_SALE_OFFER", in_season=False))

    in_season = db.get_recent_sales("p1", Rarity.LIMITED, in_season=True)
    assert [s.sale_id for s in in_season] == ["secondary-in"]
    assert in_season[0].deal_type == SECONDARY_DEAL_TYPE
    assert in_season[0].in_season is True

    classic = db.get_recent_sales("p1", Rarity.LIMITED, in_season=False)
    assert [s.sale_id for s in classic] == ["secondary-classic"]

    # Explicitly asking for primary/all still returns raw deal types
    all_sales = db.get_recent_sales(
        "p1", Rarity.LIMITED, in_season=True, deal_types=("SINGLE_SALE_OFFER", "TokenPrimaryOffer")
    )
    assert {s.sale_id for s in all_sales} == {"secondary-in", "primary-in"}


def test_floor_requires_season_class_and_excludes_legacy_unknown(tmp_path: Path) -> None:
    _cfg, db, *_ = _setup(tmp_path)
    old = Database.__new__(Database)
    del old
    # Migrated legacy snapshot has NULL in_season and must not be used
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO card_snapshots
                (card_slug, player_slug, rarity, floor_price_eur, observed_at, in_season)
            VALUES ('legacy-card', 'p-legacy', 'limited', 99.0, ?, NULL)
            """,
            (utc_now().isoformat(),),
        )
    assert db.get_latest_floor("p-legacy", Rarity.LIMITED, in_season=True) is None
    assert db.get_latest_floor("p-legacy", Rarity.LIMITED, in_season=False) is None

    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO card_snapshots
                (card_slug, player_slug, rarity, floor_price_eur, observed_at, in_season)
            VALUES ('in-card', 'p1', 'limited', 12.0, ?, 1),
                   ('classic-card', 'p1', 'limited', 4.0, ?, 0)
            """,
            (utc_now().isoformat(), utc_now().isoformat()),
        )
    assert db.get_latest_floor("p1", Rarity.LIMITED, in_season=True) == 12.0
    assert db.get_latest_floor("p1", Rarity.LIMITED, in_season=False) == 4.0


def test_ordered_idempotent_migration_preserves_old_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.execute(
        """
        INSERT INTO market_sales (sale_id, player_slug, card_slug, rarity, price_eur, currency, deal_type, sold_at)
        VALUES ('old-sale', 'p1', 'c1', 'limited', 11.0, 'EUR', 'TokenOffer', ?)
        """,
        (utc_now().isoformat(),),
    )
    conn.execute(
        """
        INSERT INTO card_snapshots (card_slug, player_slug, rarity, floor_price_eur, observed_at)
        VALUES ('old-card', 'p1', 'limited', 15.0, ?)
        """,
        (utc_now().isoformat(),),
    )
    conn.execute(
        """
        INSERT INTO positions (
            position_id, mode, card_slug, player_slug, club_slug, league_slug, rarity,
            entry_price_eur, entry_fee_eur, target_exit_eur, current_floor_eur, status, opened_at
        ) VALUES ('old-pos', 'paper', 'c1', 'p1', 'club', 'lg', 'limited', 10.0, 0.0, 12.0, 10.0, 'open', ?)
        """,
        (utc_now().isoformat(),),
    )
    conn.commit()
    conn.close()

    db = Database(db_path)
    with db.connect() as conn2:
        version = conn2.execute("PRAGMA user_version").fetchone()[0]
        old_sale = conn2.execute("SELECT * FROM market_sales WHERE sale_id = 'old-sale'").fetchone()
        old_pos = conn2.execute("SELECT * FROM positions WHERE position_id = 'old-pos'").fetchone()
        cols = {r["name"] for r in conn2.execute("PRAGMA table_info(positions)").fetchall()}
    assert version >= 1
    assert old_sale["deal_type"] == "TokenOffer"
    assert old_sale["in_season"] is None
    assert old_pos["in_season"] is None
    assert "in_season" in cols

    # Legacy unknown season rows are excluded from valuation evidence
    assert db.get_recent_sales("p1", Rarity.LIMITED, in_season=True) == []
    assert db.get_latest_floor("p1", Rarity.LIMITED, in_season=True) is None

    # Re-opening is idempotent and preserves rows
    db2 = Database(db_path)
    with db2.connect() as conn3:
        assert conn3.execute("PRAGMA user_version").fetchone()[0] == version
        assert conn3.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 1
        assert conn3.execute("SELECT COUNT(*) FROM market_sales").fetchone()[0] == 1


def test_query_shapes_match_verified_server_shapes() -> None:
    tp = PLAYER_TOKEN_PRICES_QUERY
    assert "seasonEligibility" in tp
    assert "inSeasonEligible" in tp
    assert "deal" in tp and "__typename" in tp
    assert "... on TokenOffer" in tp and "type" in tp
    assert "gbpCents" in tp
    assert "referenceCurrency" in tp
    assert "amounts" in tp

    floor = PLAYER_FLOOR_QUERY
    assert "anyPlayer" in floor
    assert "lowestPriceAnyCard" in floor
    assert "inSeason" in floor
    assert "liveSingleSaleOffer" in floor
    assert "receiverSide" in floor

    lb = UPCOMING_SO5_LEADERBOARDS_QUERY
    assert "canCompose" in lb and "value" in lb
    assert "canCompose\n" not in lb.split("}")[0]


class _FakePriceClient:
    def __init__(self, responses: dict[str, object]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, dict]] = []

    async def execute(self, query: str, variables: dict | None = None, max_retries: int = 3):
        self.calls.append((query, variables or {}))
        for marker, response in self.responses.items():
            if marker in query:
                if callable(response):
                    return response(variables or {})
                return response
        return {}


@pytest.mark.asyncio
async def test_sync_prices_converts_reference_currency_and_records_season_and_deal(tmp_path: Path) -> None:
    _, db, *_ = _setup(tmp_path)
    now = utc_now()
    responses = {
        "ConfigQuery": {"config": {"exchangeRate": {"id": "er", "rates": RATES}}},
        "PlayerTokenPrices": lambda v: {
            "tokens": {
                "tokenPrices": [
                    {
                        "id": f"tp-{v['seasonEligibility']}-secondary",
                        "date": now.isoformat(),
                        "amounts": {
                            "eurCents": None,
                            "usdCents": 1555380,
                            "gbpCents": None,
                            "wei": None,
                            "lamport": None,
                            "referenceCurrency": "USD",
                        },
                        "card": {"slug": "kubo-card", "inSeasonEligible": v["seasonEligibility"] == "IN_SEASON"},
                        "deal": {"__typename": "TokenOffer", "type": "SINGLE_SALE_OFFER"},
                    },
                    {
                        "id": f"tp-{v['seasonEligibility']}-primary",
                        "date": now.isoformat(),
                        "amounts": {"eurCents": 9999, "referenceCurrency": "EUR"},
                        "card": {"slug": "kubo-card", "inSeasonEligible": v["seasonEligibility"] == "IN_SEASON"},
                        "deal": {"__typename": "TokenPrimaryOffer"},
                    },
                    {
                        "id": f"tp-{v['seasonEligibility']}-unknown",
                        "date": now.isoformat(),
                        "amounts": {"eurCents": 8888, "referenceCurrency": "EUR"},
                        "card": {"slug": "kubo-card", "inSeasonEligible": v["seasonEligibility"] == "IN_SEASON"},
                        "deal": {"__typename": "MysteryDeal"},
                    },
                ]
            }
        },
    }
    client = _FakePriceClient(responses)
    res = await sync_player_prices(client, db, ["kubo"], Rarity.LIMITED)  # type: ignore[arg-type]
    # primary/unknown rows are persisted with raw deal types but excluded from secondary queries
    assert res["sales_recorded"] == 6
    seasons = {c[1]["seasonEligibility"] for c in client.calls if "PlayerTokenPrices" in c[0]}
    assert seasons == {"IN_SEASON", "CLASSIC"}

    in_sales = db.get_recent_sales("kubo", Rarity.LIMITED, in_season=True)
    classic_sales = db.get_recent_sales("kubo", Rarity.LIMITED, in_season=False)
    assert len(in_sales) == 1 and in_sales[0].sale_id == "tp-IN_SEASON-secondary"
    assert in_sales[0].price_eur == pytest.approx((1555380 / 100.0) / RATES["eth"]["usd"] * RATES["eth"]["eur"])
    assert in_sales[0].deal_type == "SINGLE_SALE_OFFER"
    assert in_sales[0].in_season is True
    assert classic_sales[0].in_season is False


@pytest.mark.asyncio
async def test_sync_prices_returns_error_details_and_stops_on_circuit_breaker(tmp_path: Path) -> None:
    _, db, *_ = _setup(tmp_path)

    class _TripClient:
        def __init__(self) -> None:
            self.calls = 0

        async def execute(self, query: str, variables: dict | None = None, max_retries: int = 3):
            self.calls += 1
            if "ConfigQuery" in query:
                return {"config": {"exchangeRate": {"id": "er", "rates": RATES}}}
            db.trip_circuit_breaker("upstream failure")
            raise SorareAPIError("HTTP 500", status_code=500)

    client = _TripClient()
    res = await sync_player_prices(client, db, ["p1", "p2"], Rarity.LIMITED)  # type: ignore[arg-type]
    assert res["errors"] >= 1
    assert res["error_details"]
    assert any("p1" in str(detail) for detail in res["error_details"])
    # p2 must not be queried after the breaker tripped
    assert client.calls <= 2  # config + first player call only


@pytest.mark.asyncio
async def test_sync_squad_filters_nba_and_persists_competitions_for_lineup_check(tmp_path: Path) -> None:
    cfg, db, audit, guardrails, broker = _setup(tmp_path)

    class _SquadClient:
        async def execute(self, query: str, variables: dict | None = None, max_retries: int = 3):
            if "MyOwnedCards" in query:
                return {"football": {"allCards": {"pageInfo": {"hasNextPage": False}, "nodes": []}}}
            if "UpcomingSo5Leaderboards" in query:
                assert "canCompose" in query
                return {
                    "so5": {
                        "upcomingLeaderboardsPaginated": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": [
                                {
                                    "id": "So5Leaderboard:football-1",
                                    "slug": "football-limited-all-star",
                                    "displayName": "Football Limited All-Star",
                                    "canCompose": {"value": True},
                                    "so5Fixture": {
                                        "slug": "gw-1",
                                        "gameWeek": 1,
                                        "startDate": "2026-12-30T00:00:00Z",
                                        "endDate": "2027-01-02T00:00:00Z",
                                        "cutOffDate": "2026-12-30T12:00:00Z",
                                        "aasmState": "opened",
                                    },
                                    "rules": {"rarities": ["limited"], "age": None, "leagues": [], "sameActiveClub": {"max": 3}},
                                },
                                {
                                    "id": "So5Leaderboard:nba-1",
                                    "slug": "nba-limited-all-star",
                                    "displayName": "NBA Limited All-Star",
                                    "canCompose": {"value": True},
                                    "so5Fixture": {"slug": "nba-gw", "gameWeek": 1},
                                    "rules": {"rarities": ["limited"]},
                                },
                            ],
                        }
                    }
                }
            return {}

    client = _SquadClient()
    res = await sync_owned_squad_and_gameweek(client, db, Rarity.LIMITED)  # type: ignore[arg-type]
    assert len(res["competitions"]) == 1
    assert res["competitions"][0]["slug"] == "football-limited-all-star"
    stored = db.get_competitions()
    assert len(stored) == 1
    assert stored[0].slug == "football-limited-all-star"

    # With no explicit competitions, lineup-check uses persisted competitions (not invented fallback)
    lu_with_stored = await run_lineup_check(cfg, db, guardrails, audit, broker)
    assert lu_with_stored["competitions"] == ["football-limited-all-star"]
    assert "limited-all-star" not in json.dumps(lu_with_stored.get("lineups", []))

    # A fresh DB with nothing stored must say so instead of inventing limited-all-star
    cfg2, db2, audit2, guard2, broker2 = _setup(tmp_path / "empty")
    lu_empty = await run_lineup_check(cfg2, db2, guard2, audit2, broker2)
    assert lu_empty["lineups"] == []
    assert lu_empty.get("message") or lu_empty.get("reason")
    assert "limited-all-star" not in json.dumps(lu_empty).replace("football-limited-all-star", "")


@pytest.mark.asyncio
async def test_settlement_uses_player_floor_query_keyed_by_season(tmp_path: Path) -> None:
    cfg, db, _audit, _guardrails, broker = _setup(tmp_path)
    now = utc_now()
    with db.connect() as conn:
        for pid, in_season in (("pos-in", 1), ("pos-classic", 0)):
            conn.execute(
                """
                INSERT INTO positions (
                    position_id, mode, card_slug, player_slug, club_slug, league_slug, rarity,
                    entry_price_eur, entry_fee_eur, target_exit_eur, current_floor_eur, status,
                    opened_at, in_season
                ) VALUES (?, 'paper', ?, 'kubo', 'club', 'lg', 'limited', 10.0, 0.0, 100.0, 5.0, 'open', ?, ?)
                """,
                (pid, f"card-{pid}", now.isoformat(), in_season),
            )

    class _FloorClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []

        async def execute(self, query: str, variables: dict | None = None, max_retries: int = 3):
            self.calls.append((query, variables or {}))
            if "ConfigQuery" in query:
                return {"config": {"exchangeRate": {"id": "er", "rates": RATES}}}
            if "PlayerFloor" in query:
                assert "lowestPriceAnyCard" in query
                cents = 800 if variables["inSeason"] else 2000
                return {
                    "anyPlayer": {
                        "slug": "kubo",
                        "lowestPriceAnyCard": {
                            "slug": f"floor-{variables['inSeason']}",
                            "inSeasonEligible": bool(variables["inSeason"]),
                            "liveSingleSaleOffer": {
                                "id": f"offer-{variables['inSeason']}",
                                "receiverSide": {"amounts": {"eurCents": cents, "referenceCurrency": "EUR"}},
                            },
                        },
                    }
                }
            return {}

    client = _FloorClient()
    res = await settle_paper_positions(db, broker, cfg, client=client)  # type: ignore[arg-type]
    open_by_id = {p["position_id"]: p for p in db.get_open_positions("paper")}
    assert open_by_id["pos-in"]["current_floor_eur"] == pytest.approx(8.0)
    assert open_by_id["pos-classic"]["current_floor_eur"] == pytest.approx(20.0)
    assert res["floors_used"]
    assert any("PlayerFloor" in q for q, _ in client.calls)
    # New snapshots carry season class
    assert db.get_latest_floor("kubo", Rarity.LIMITED, in_season=True) == pytest.approx(8.0)
    assert db.get_latest_floor("kubo", Rarity.LIMITED, in_season=False) == pytest.approx(20.0)
