"""Regression tests for Task 1 review findings (execution, signing checks, reconcile, sync)."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from sorare_agent import cli
from sorare_agent.api.graphql_client import SorareAPIError, SorareGraphQLClient
from sorare_agent.config import AgentConfig, ExecutionMode
from sorare_agent.execution.executor import OrderExecutor
from sorare_agent.models import (
    Rarity,
    SupportedCurrency,
    TradeAction,
    TradeIntent,
    utc_now,
)
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.safety.guardrails import HardGuardrails
from sorare_agent.services.sync import (
    reconcile_unknown_order,
    sync_owned_squad_and_gameweek,
)
from sorare_agent.storage.db import Database
from sorare_agent.trading.paper_broker import PaperBroker

OFFICIAL_TEST_ETH_KEY = "0xa9405b77d085276e4b6e35cf494e83f0533d4751fc13e2fdceb6229330ef5146"
OFFICIAL_SOLANA_ADDR = "8ixw6XQW2tuZhc1xgbhh6bq6YvL5K5nXLsN9LjrzMrxq"
RATES = {
    "eth": {"eur": 1456.26, "gbp": 1218.59, "sol": 26.3377, "usd": 1555.38},
}


class _StaticSecrets:
    def __init__(self, data: dict[str, str]) -> None:
        self._data = data

    def get(self, key: str) -> str | None:
        return self._data.get(key)


def _eur_to_lamports(eur: float) -> str:
    sol = eur / RATES["eth"]["eur"] * RATES["eth"]["sol"]
    return str(round(sol * 1e9))


def _bank_auth(amount_lamports: str, fee: str = "0") -> dict:
    return {
        "fingerprint": "fp-bank",
        "request": {
            "__typename": "SolanaBankTransferAuthorizationRequest",
            "authority": "C2C7r9XqyTUTQEgeEtuyxsjdTRQ88Hn5sFRdTzmhmPTz",
            "amount": amount_lamports,
            "bankProgramAddress": "8JbCYE7Zobe45cbbHZYKF87bbJQ54oCowuAbB9QzSUxh",
            "expirationTimestamp": 1763476014,
            "feeAmount": fee,
            "nonce": "2",
            "originator": "Dv8A8XKBz5QARFKZ5Kewdk8myCDcne9wiD7ULTanHKU",
            "receiverAddress": "2kW2HNBKLtvexM8mTX4r5UqT1Hsn1k5XTvYxq9LfzD1g",
            "senderAddress": OFFICIAL_SOLANA_ADDR,
        },
    }


def _token_auth(asset_id: str) -> dict:
    return {
        "fingerprint": "fp-token",
        "request": {
            "__typename": "SolanaTokenTransferAuthorizationRequest",
            "assetId": asset_id,
            "leafIndex": 5,
            "merkleTreeAddress": "CS7kYFjkSW9iPmCZpmNv5jwyE9FmLzR95ag2bpwtM8uF",
            "originator": "Dv8A8XKBz5QARFKZ5Kewdk8myCDcne9wiD7ULTanHKU",
            "receiverAddress": "cZq5d4nCqUJoysDh49TPRBSXgFx5dsP9Ho4PVjGgYEDY",
            "senderAddress": OFFICIAL_SOLANA_ADDR,
            "expirationTimestamp": 1763482762,
            "nonce": "3",
            "transferProxyProgramAddress": "Gz9o1yxV5kVfyC53fFu7StTVeetPZWa2sohzvxJiLxMP",
        },
    }


def _intent(action: TradeAction = TradeAction.BUY_OFFER, *, price: float = 12.0, idx: int = 1) -> TradeIntent:
    return TradeIntent(
        action=action,
        card_slug=f"card-{idx}",
        asset_id=f"asset-{idx}",
        player_slug=f"player-{idx}",
        club_slug=f"club-{idx}",
        league_slug=f"league-{idx}",
        rarity=Rarity.LIMITED,
        price_eur=price,
        currency=SupportedCurrency.EUR,
        market_median_eur=max(price + 3.0, 15.0),
        market_floor_eur=max(price + 2.0, 14.0),
        expected_profit_eur=2.0,
        expected_roi=0.1,
        offer_id=f"SingleSaleOffer:offer-{idx}",
        auction_id=f"TokenAuction:auction-{idx}" if action == TradeAction.BID_AUCTION else None,
        reason="review fix test",
    )


async def _no_sleep(_: float) -> None:
    return None


def _setup(
    tmp_path: Path,
    *,
    mode: ExecutionMode = ExecutionMode.APPROVAL,
    auths: list[dict] | None = None,
    rates: dict | None = None,
    config_payload: dict | None = None,
    final_response=None,
    prepare_error_payload: dict | None = None,
    config_kwargs: dict | None = None,
):
    cfg = AgentConfig(
        mode=mode,
        db_path=tmp_path / "review.db",
        audit_log_path=tmp_path / "audit.jsonl",
        reports_dir=tmp_path / "reports",
        kill_switch_file=tmp_path / "STOP",
        **(config_kwargs or {}),
    )
    db = Database(cfg.db_path)
    audit = AuditLogger(db, cfg.audit_log_path)
    guardrails = HardGuardrails(cfg, db, audit)
    broker = PaperBroker(cfg, db, guardrails, audit)
    calls: list[str] = []
    auth_list = [_bank_auth(_eur_to_lamports(1.0))] if auths is None else auths
    rates_map = RATES if rates is None else rates

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        q = body["query"]
        if "ConfigQuery" in q:
            calls.append("config")
            if config_payload is not None:
                return httpx.Response(200, json=config_payload)
            return httpx.Response(
                200,
                json={
                    "data": {
                        "config": {
                            "exchangeRate": {"id": "ExchangeRate:test-1", "rates": rates_map}
                        }
                    }
                },
            )
        if "PrepareAcceptOffer" in q:
            calls.append("prepare_accept")
            if prepare_error_payload is not None:
                return httpx.Response(200, json=prepare_error_payload)
            return httpx.Response(
                200,
                json={"data": {"prepareAcceptOffer": {"authorizations": auth_list, "errors": []}}},
            )
        if "PrepareBid" in q:
            calls.append("prepare_bid")
            if prepare_error_payload is not None:
                return httpx.Response(200, json=prepare_error_payload)
            return httpx.Response(
                200,
                json={"data": {"prepareBid": {"authorizations": auth_list, "errors": []}}},
            )
        if "PrepareOffer" in q:
            calls.append("prepare_offer")
            if prepare_error_payload is not None:
                return httpx.Response(200, json=prepare_error_payload)
            return httpx.Response(
                200,
                json={"data": {"prepareOffer": {"authorizations": auth_list, "errors": []}}},
            )
        if q.strip().startswith("mutation AcceptOffer"):
            calls.append("accept")
            if final_response is not None:
                return final_response(req)
            return httpx.Response(
                200,
                json={"data": {"acceptOffer": {"tokenOffer": {"id": "SingleSaleOffer:accepted-1"}, "errors": []}}},
            )
        if q.strip().startswith("mutation Bid"):
            calls.append("bid")
            if final_response is not None:
                return final_response(req)
            return httpx.Response(
                200, json={"data": {"bid": {"tokenBid": {"id": "TokenBid:bid-1"}, "errors": []}}}
            )
        if q.strip().startswith("mutation CreateSingleSaleOffer"):
            calls.append("create_offer")
            if final_response is not None:
                return final_response(req)
            return httpx.Response(
                200,
                json={
                    "data": {
                        "createSingleSaleOffer": {
                            "tokenOffer": {"id": "SingleSaleOffer:listed-1"},
                            "errors": [],
                        }
                    }
                },
            )
        return httpx.Response(200, json={"data": {}})

    secrets = _StaticSecrets({"SORARE_ETH_PRIVATE_KEY": OFFICIAL_TEST_ETH_KEY})
    client = SorareGraphQLClient(
        cfg,
        secrets=secrets,
        db=db,
        use_exec_credentials=True,
        transport=httpx.MockTransport(handler),
        sleep_fn=_no_sleep,
    )
    executor = OrderExecutor(cfg, db, guardrails, audit, broker, secrets=secrets, exec_client=client)
    return cfg, db, audit, guardrails, broker, executor, client, calls


# --- Review item 1 & 2: final mutation exceptions and classification ---


@pytest.mark.asyncio
async def test_client_non_json_body_raises_sorare_api_error(tmp_path: Path) -> None:
    cfg = AgentConfig(db_path=tmp_path / "x.db", audit_log_path=tmp_path / "a.jsonl")

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>gateway</html>", headers={"content-type": "text/html"})

    client = SorareGraphQLClient(
        cfg, db=Database(cfg.db_path), transport=httpx.MockTransport(handler), sleep_fn=_no_sleep
    )
    with pytest.raises(SorareAPIError):
        await client.execute("query Broken { viewer { id } }")


@pytest.mark.asyncio
async def test_final_non_json_200_is_unknown_not_failed(tmp_path: Path) -> None:
    def final(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not-json", headers={"content-type": "text/plain"})

    _cfg, db, _audit, _guardrails, _broker, executor, _client, calls = _setup(tmp_path, final_response=final)
    res = await executor.process_intent(_intent(price=15.0), human_approved=True)
    assert res["executed"] is False
    assert res["status"] == "unknown"
    assert calls.count("accept") == 1
    order = db.get_order(res["order_id"])
    assert order["status"] == "unknown"
    assert db.get_daily_stats("approval")["spend_eur"] == pytest.approx(15.0)
    assert int(db.get_circuit_breaker()["tripped"]) == 1


@pytest.mark.asyncio
async def test_final_local_finalization_exception_leaves_order_unknown(tmp_path: Path, monkeypatch) -> None:
    _cfg, db, _audit, _guardrails, _broker, executor, _client, _calls = _setup(tmp_path)

    def boom(*args, **kwargs):
        raise RuntimeError("local sqlite failure after remote success")

    monkeypatch.setattr(db, "finalize_buy_order", boom)
    res = await executor.process_intent(_intent(price=13.0), human_approved=True)
    assert res["executed"] is False
    assert res["status"] == "unknown"
    order = db.get_order(res["order_id"])
    assert order["status"] == "unknown"
    assert db.get_daily_stats("approval")["spend_eur"] == pytest.approx(13.0)
    assert int(db.get_circuit_breaker()["tripped"]) == 1


@pytest.mark.asyncio
async def test_final_cancellation_records_unknown_and_reraises(tmp_path: Path, monkeypatch) -> None:
    _cfg, db, _audit, _guardrails, _broker, executor, _client, _calls = _setup(tmp_path)

    def cancel(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(db, "finalize_buy_order", cancel)
    with pytest.raises(asyncio.CancelledError):
        await executor.process_intent(_intent(price=14.0), human_approved=True)
    with db.connect() as conn:
        order = dict(conn.execute("SELECT * FROM orders").fetchone())
    assert order["status"] == "unknown"
    assert db.get_daily_stats("approval")["spend_eur"] == pytest.approx(14.0)
    assert int(db.get_circuit_breaker()["tripped"]) == 1


@pytest.mark.asyncio
async def test_final_mutation_classification_rules(tmp_path: Path) -> None:
    cases = [
        ("graphql_200", httpx.Response(200, json={"errors": [{"message": "ambiguous"}]}), "unknown"),
        ("http_408", httpx.Response(408), "unknown"),
        ("http_409", httpx.Response(409), "unknown"),
        ("http_400", httpx.Response(400), "failed"),
        ("http_429", httpx.Response(429, headers={"Retry-After": "0"}), "failed"),
        (
            "payload_errors",
            httpx.Response(200, json={"data": {"acceptOffer": {"tokenOffer": None, "errors": [{"message": "x"}]}}}),
            "failed",
        ),
    ]
    for name, response, expected in cases:
        def final(req: httpx.Request, r: httpx.Response = response) -> httpx.Response:
            return r

        _cfg, db, _audit, _guardrails, _broker, executor, _client, _calls = _setup(tmp_path / name, final_response=final)
        res = await executor.process_intent(_intent(price=10.0), human_approved=True)
        assert res["executed"] is False
        assert res["status"] == expected, name
        order = db.get_order(res["order_id"])
        assert order["status"] == expected, name
        spend = db.get_daily_stats("approval")["spend_eur"]
        if expected == "unknown":
            assert spend == pytest.approx(10.0), name
            assert int(db.get_circuit_breaker()["tripped"]) == 1, name
        else:
            assert spend == 0.0, name


# --- Review item 3: daily count/spend survive same-day close ---


def test_paper_daily_caps_count_after_same_day_close(tmp_path: Path) -> None:
    cfg = AgentConfig(
        mode=ExecutionMode.PAPER,
        db_path=tmp_path / "paper.db",
        audit_log_path=tmp_path / "audit.jsonl",
        reports_dir=tmp_path / "reports",
        kill_switch_file=tmp_path / "STOP",
    )
    db = Database(cfg.db_path)
    audit = AuditLogger(db, cfg.audit_log_path)
    guardrails = HardGuardrails(cfg, db, audit)
    broker = PaperBroker(cfg, db, guardrails, audit)
    intent = _intent(price=12.0)
    res = broker.submit_paper_buy(intent)
    assert res["executed"] is True
    order_price = db.get_order(res["order_id"])["price_eur"]
    before = db.get_daily_stats("paper")
    assert before["trade_count"] == 1
    assert before["spend_eur"] == pytest.approx(order_price)
    # Force a conservative stop-loss exit (no instant take-profit at floor)
    broker.mark_and_settle({intent.player_slug: 5.0}, as_of=utc_now())
    after = db.get_daily_stats("paper")
    assert after["trade_count"] == 1
    assert after["spend_eur"] == pytest.approx(order_price)
    assert after["deployed_eur"] == 0.0
    assert db.get_concentration_exposure("paper")["total_eur"] == 0.0


@pytest.mark.asyncio
async def test_live_daily_caps_count_after_same_day_close(tmp_path: Path) -> None:
    _cfg, db, _audit, _guardrails, _broker, executor, _client, _calls = _setup(tmp_path)
    res = await executor.process_intent(_intent(price=12.0), human_approved=True)
    assert res["executed"] is True
    with db.connect() as conn:
        conn.execute(
            "UPDATE positions SET status = 'closed', closed_at = ? WHERE position_id = ?",
            (utc_now().isoformat(), res["position_id"]),
        )
    after = db.get_daily_stats("approval")
    assert after["trade_count"] == 1
    assert after["spend_eur"] == pytest.approx(12.0)
    assert after["deployed_eur"] == 0.0
    assert db.get_concentration_exposure("approval")["total_eur"] == 0.0


# --- Review item 4: verify authorizations before signing ---


@pytest.mark.asyncio
async def test_bank_transfer_overage_missing_rates_unparsable_and_empty_refused(tmp_path: Path) -> None:
    # More than 3% over intent.price_eur: 14.5 > 14 * 1.03
    _cfg, db, _audit, _guardrails, _broker, executor, _client, calls = _setup(
        tmp_path / "over", auths=[_bank_auth(_eur_to_lamports(14.5))]
    )
    res = await executor.process_intent(_intent(price=14.0), human_approved=True)
    assert res["executed"] is False
    assert res["status"] == "failed"
    assert calls.count("accept") == 0
    assert db.get_daily_stats("approval")["spend_eur"] == 0.0

    # Within 3%: 14.4 <= 14 * 1.03 -> allowed
    _cfg, _db, _audit, _guardrails, _broker, executor, _client, calls = _setup(
        tmp_path / "within", auths=[_bank_auth(_eur_to_lamports(14.4))]
    )
    res = await executor.process_intent(_intent(price=14.0), human_approved=True)
    assert res["executed"] is True
    assert calls.count("accept") == 1

    # Missing rates refused
    _cfg, _db, _audit, _guardrails, _broker, executor, _client, calls = _setup(
        tmp_path / "norates",
        config_payload={"data": {"config": {"exchangeRate": {"id": "er-1"}}}},
    )
    res = await executor.process_intent(_intent(price=14.0), human_approved=True)
    assert res["executed"] is False
    assert calls.count("accept") == 0

    # Unparsable amount refused
    _cfg, _db, _audit, _guardrails, _broker, executor, _client, calls = _setup(
        tmp_path / "unparsable", auths=[_bank_auth("not-a-number")]
    )
    res = await executor.process_intent(_intent(price=14.0), human_approved=True)
    assert res["executed"] is False
    assert calls.count("accept") == 0

    # No authorizations on buy/bid refused
    for action, sub in ((TradeAction.BUY_OFFER, "empty_buy"), (TradeAction.BID_AUCTION, "empty_bid")):
        _cfg, _db, _audit, _guardrails, _broker, executor, _client, calls = _setup(tmp_path / sub, auths=[])
        res = await executor.process_intent(_intent(action, price=14.0), human_approved=True)
        assert res["executed"] is False, action
        assert calls.count("accept") == 0 and calls.count("bid") == 0, action


@pytest.mark.asyncio
async def test_multiple_bank_transfers_are_summed_and_fee_included(tmp_path: Path) -> None:
    # Two transfers of EUR 10 each sum to 20 > 15 * 1.03
    _cfg, _db, _audit, _guardrails, _broker, executor, _client, calls = _setup(
        tmp_path,
        auths=[_bank_auth(_eur_to_lamports(10.0)), _bank_auth(_eur_to_lamports(10.0))],
    )
    res = await executor.process_intent(_intent(price=15.0), human_approved=True)
    assert res["executed"] is False
    assert calls.count("accept") == 0

    # Fee pushes it over
    _cfg, _db, _audit, _guardrails, _broker, executor, _client, calls = _setup(
        tmp_path / "fee",
        auths=[_bank_auth(_eur_to_lamports(1.0), fee=_eur_to_lamports(14.0))],
    )
    res = await executor.process_intent(_intent(price=14.0), human_approved=True)
    assert res["executed"] is False
    assert calls.count("accept") == 0


@pytest.mark.asyncio
async def test_configurable_tolerance_allows_overage(tmp_path: Path) -> None:
    _cfg, _db, _audit, _guardrails, _broker, executor, _client, calls = _setup(
        tmp_path,
        auths=[_bank_auth(_eur_to_lamports(14.5))],
        config_kwargs={"authorization_amount_tolerance_ratio": 0.05},
    )
    res = await executor.process_intent(_intent(price=14.0), human_approved=True)
    assert res["executed"] is True
    assert calls.count("accept") == 1


@pytest.mark.asyncio
async def test_list_for_sale_requires_matching_token_asset_rejects_bank_and_records_open(tmp_path: Path) -> None:
    intent = _intent(TradeAction.LIST_FOR_SALE, price=15.0)

    # Matching token transfer -> success, order open, no position, no buy exposure
    _cfg, db, _audit, _guardrails, _broker, executor, _client, calls = _setup(
        tmp_path / "match", auths=[_token_auth(intent.asset_id)]
    )
    res = await executor.process_intent(intent, human_approved=True)
    assert res["executed"] is True
    assert res["order_status"] == "open"
    order = db.get_order(res["order_id"])
    assert order["status"] == "open"
    assert db.get_open_positions("approval") == []
    stats = db.get_daily_stats("approval")
    assert stats["spend_eur"] == 0.0
    assert stats["deployed_eur"] == 0.0
    assert db.get_concentration_exposure("approval")["total_eur"] == 0.0

    # Mismatched token assetId refused
    _cfg, _db, _audit, _guardrails, _broker, executor, _client, calls = _setup(
        tmp_path / "mismatch", auths=[_token_auth("different-asset")]
    )
    res = await executor.process_intent(intent, human_approved=True)
    assert res["executed"] is False
    assert calls.count("create_offer") == 0

    # Bank transfer refused for listing
    _cfg, db, _audit, _guardrails, _broker, executor, _client, calls = _setup(
        tmp_path / "bank", auths=[_bank_auth(_eur_to_lamports(1.0))]
    )
    res = await executor.process_intent(intent, human_approved=True)
    assert res["executed"] is False
    assert calls.count("create_offer") == 0


# --- Review item 5: stale submitting reconcile and unresolved status listing ---


def _insert_order(
    db: Database,
    *,
    order_id: str,
    status: str,
    created_at: str,
    action: str = "BUY_OFFER",
    price: float = 12.0,
) -> None:
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO orders (
                order_id, intent_id, mode, action, card_slug, player_slug, club_slug, league_slug,
                rarity, price_eur, fee_eur, slippage_eur, status, created_at, in_season
            ) VALUES (?, ?, 'approval', ?, ?, 'p1', 'club', 'league', 'limited', ?, 0.0, 0.0, ?, ?, 1)
            """,
            (order_id, f"intent-{order_id}", action, f"card-{order_id}", price, status, created_at),
        )


def test_reconcile_stale_submitting_and_status_lists_unresolved(tmp_path: Path, monkeypatch, capsys) -> None:
    cfg = AgentConfig(
        mode=ExecutionMode.APPROVAL,
        db_path=tmp_path / "rec.db",
        audit_log_path=tmp_path / "audit.jsonl",
        reports_dir=tmp_path / "reports",
        kill_switch_file=tmp_path / "STOP",
    )
    db = Database(cfg.db_path)
    audit = AuditLogger(db, cfg.audit_log_path)
    guardrails = HardGuardrails(cfg, db, audit)
    broker = PaperBroker(cfg, db, guardrails, audit)
    now = utc_now()
    old_ts = (now - timedelta(minutes=11)).isoformat()
    _insert_order(db, order_id="sub-old", status="submitting", created_at=old_ts)
    _insert_order(db, order_id="sub-new", status="submitting", created_at=now.isoformat())
    _insert_order(db, order_id="unk-1", status="unknown", created_at=old_ts)

    res = reconcile_unknown_order("sub-old", "filled", cfg, db, audit)
    assert res["resolved"] is True
    assert db.get_order("sub-old")["status"] == "filled"
    assert db.get_open_positions("approval")

    recent = reconcile_unknown_order("sub-new", "failed", cfg, db, audit)
    assert recent["resolved"] is False
    assert db.get_order("sub-new")["status"] == "submitting"

    unresolved_ids = {o["order_id"] for o in db.get_unresolved_orders()}
    assert unresolved_ids == {"sub-new", "unk-1"}

    monkeypatch.setattr(
        cli,
        "_bootstrap",
        lambda env_file=None, with_exec_client=False: (cfg, db, audit, guardrails, broker, None),
    )
    cli.main(["status"])
    out = json.loads(capsys.readouterr().out)
    assert {o["order_id"] for o in out["unresolved_orders"]} == {"sub-new", "unk-1"}


# --- Review item 7: leaderboard pagination and persistence ---


class _LeaderboardClient:
    def __init__(self, pages: list[dict], *, fail_leaderboards: bool = False) -> None:
        self.pages = pages
        self.fail_leaderboards = fail_leaderboards
        self.leaderboard_calls: list[dict] = []

    async def execute(self, query: str, variables: dict | None = None, max_retries: int = 3):
        variables = variables or {}
        if "MyOwnedCards" in query:
            return {"football": {"allCards": {"pageInfo": {"hasNextPage": False}, "nodes": []}}}
        if "UpcomingSo5Leaderboards" in query:
            if self.fail_leaderboards:
                raise SorareAPIError("HTTP 500", status_code=500)
            self.leaderboard_calls.append(dict(variables))
            idx = int(variables.get("after") or 0)
            return {
                "so5": {
                    "upcomingLeaderboardsPaginated": self.pages[idx],
                }
            }
        if "PlayerFloor" in query:
            return {}
        return {}


def _lb_node(slug: str) -> dict:
    return {
        "id": f"So5Leaderboard:{slug}",
        "slug": slug,
        "displayName": slug,
        "canCompose": {"value": True},
        "so5Fixture": {
            "slug": f"gw-{slug}",
            "gameWeek": 1,
            "startDate": "2026-12-30T00:00:00Z",
            "endDate": "2027-01-02T00:00:00Z",
            "cutOffDate": "2026-12-30T12:00:00Z",
            "aasmState": "opened",
        },
        "rules": {"rarities": ["limited"], "age": None, "leagues": [], "sameActiveClub": {"max": 3}},
    }


def _page(nodes: list[dict], *, has_next: bool = False, end_cursor: str | None = None) -> dict:
    return {
        "pageInfo": {"hasNextPage": has_next, "endCursor": end_cursor},
        "nodes": nodes,
    }


@pytest.mark.asyncio
async def test_leaderboards_paginate_past_nba_and_preserve_on_empty_or_failed_sync(tmp_path: Path) -> None:
    cfg = AgentConfig(db_path=tmp_path / "lb.db", audit_log_path=tmp_path / "a.jsonl")
    db = Database(cfg.db_path)
    pages = [
        _page([_lb_node("nba-limited-all-star")], has_next=True, end_cursor="1"),
        _page([_lb_node("football-limited-all-star")], has_next=False, end_cursor=None),
    ]
    client = _LeaderboardClient(pages)
    res = await sync_owned_squad_and_gameweek(client, db, Rarity.LIMITED)  # type: ignore[arg-type]
    assert [c["slug"] for c in res["competitions"]] == ["football-limited-all-star"]
    assert len(client.leaderboard_calls) == 2
    assert client.leaderboard_calls[0].get("after") is None
    assert client.leaderboard_calls[1].get("after") == "1"
    stored = db.get_competitions()
    assert [c.slug for c in stored] == ["football-limited-all-star"]

    # Empty football result must not erase previously stored competitions
    empty_client = _LeaderboardClient([_page([_lb_node("nba-only")])])
    await sync_owned_squad_and_gameweek(empty_client, db, Rarity.LIMITED)  # type: ignore[arg-type]
    assert [c.slug for c in db.get_competitions()] == ["football-limited-all-star"]

    # Failed leaderboard sync must not erase previously stored competitions
    fail_client = _LeaderboardClient([], fail_leaderboards=True)
    with pytest.raises(SorareAPIError):
        await sync_owned_squad_and_gameweek(fail_client, db, Rarity.LIMITED)  # type: ignore[arg-type]
    assert [c.slug for c in db.get_competitions()] == ["football-limited-all-star"]

    # Bounded pagination: never follow more than 10 pages
    endless = [_page([_lb_node("nba-endless")], has_next=True, end_cursor=str(i + 1)) for i in range(20)]
    bounded_client = _LeaderboardClient(endless)
    await sync_owned_squad_and_gameweek(bounded_client, db, Rarity.LIMITED)  # type: ignore[arg-type]
    assert len(bounded_client.leaderboard_calls) == 10
