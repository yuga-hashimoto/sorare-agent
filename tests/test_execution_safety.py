"""Tests for live execution safety: reservations, outcomes, retries, claims, and expiry."""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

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
from sorare_agent.services.sync import approve_pending_intent
from sorare_agent.storage.db import Database
from sorare_agent.trading.paper_broker import PaperBroker

OFFICIAL_TEST_ETH_KEY = "0xa9405b77d085276e4b6e35cf494e83f0533d4751fc13e2fdceb6229330ef5146"
OFFICIAL_SOLANA_ADDR = "8ixw6XQW2tuZhc1xgbhh6bq6YvL5K5nXLsN9LjrzMrxq"


def _valid_bank_auth() -> dict:
    return {
        "fingerprint": "fp-bank",
        "request": {
            "__typename": "SolanaBankTransferAuthorizationRequest",
            "authority": "C2C7r9XqyTUTQEgeEtuyxsjdTRQ88Hn5sFRdTzmhmPTz",
            "amount": "1000000",
            "bankProgramAddress": "8JbCYE7Zobe45cbbHZYKF87bbJQ54oCowuAbB9QzSUxh",
            "expirationTimestamp": 1763476014,
            "feeAmount": "0",
            "nonce": "2",
            "originator": "Dv8A8XKBz5QARFKZ5Kewdk8myCDcne9wiD7ULTanHKU",
            "receiverAddress": "2kW2HNBKLtvexM8mTX4r5UqT1Hsn1k5XTvYxq9LfzD1g",
            "senderAddress": OFFICIAL_SOLANA_ADDR,
        },
    }


class _StaticSecrets:
    def __init__(self, data: dict[str, str]) -> None:
        self._data = data

    def get(self, key: str) -> str | None:
        return self._data.get(key)


def _intent(
    *,
    idx: int = 0,
    price: float = 20.0,
    player: str | None = None,
    action: TradeAction = TradeAction.BUY_OFFER,
    in_season: bool = True,
) -> TradeIntent:
    player_slug = player or f"player-{idx}"
    return TradeIntent(
        action=action,
        card_slug=f"{player_slug}-2026-limited-{idx}",
        asset_id=f"asset-{idx}",
        player_slug=player_slug,
        club_slug=f"club-{idx}",
        league_slug=f"league-{idx}",
        rarity=Rarity.LIMITED,
        price_eur=price,
        currency=SupportedCurrency.EUR,
        market_median_eur=price + 2.0,
        market_floor_eur=price + 1.0,
        expected_profit_eur=2.0,
        expected_roi=0.1,
        fee_eur=0.0,
        offer_id=f"SingleSaleOffer:target-{idx}",
        auction_id=f"TokenAuction:target-{idx}" if action == TradeAction.BID_AUCTION else None,
        in_season=in_season,
        reason="execution safety test",
    )


def _setup(tmp_path: Path, *, mode: ExecutionMode = ExecutionMode.APPROVAL, **cfg_kwargs):
    cfg = AgentConfig(
        mode=mode,
        db_path=tmp_path / "exec.db",
        audit_log_path=tmp_path / "audit.jsonl",
        reports_dir=tmp_path / "reports",
        kill_switch_file=tmp_path / "STOP",
        **cfg_kwargs,
    )
    db = Database(cfg.db_path)
    audit = AuditLogger(db, cfg.audit_log_path)
    guardrails = HardGuardrails(cfg, db, audit)
    broker = PaperBroker(cfg, db, guardrails, audit)
    return cfg, db, audit, guardrails, broker


def _make_executor(tmp_path: Path, handler, *, mode: ExecutionMode = ExecutionMode.APPROVAL, **cfg_kwargs):
    cfg, db, audit, guardrails, broker = _setup(tmp_path, mode=mode, **cfg_kwargs)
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
    return cfg, db, audit, guardrails, broker, executor, client


async def _no_sleep(_: float) -> None:
    return None


def _successful_handler(calls: list[str], *, final_response=None):
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        q = body["query"]
        if "ConfigQuery" in q:
            calls.append("config")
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
            calls.append("prepare_accept")
            return httpx.Response(
                200,
                json={"data": {"prepareAcceptOffer": {"authorizations": [_valid_bank_auth()], "errors": []}}},
            )
        if "PrepareBid" in q:
            calls.append("prepare_bid")
            return httpx.Response(
                200,
                json={"data": {"prepareBid": {"authorizations": [_valid_bank_auth()], "errors": []}}},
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
        return httpx.Response(200, json={"data": {}})

    return handler


@pytest.mark.asyncio
async def test_ten_approved_eur20_buys_never_exceed_daily_spend_cap(tmp_path: Path) -> None:
    calls: list[str] = []
    _cfg, db, _audit, _guardrails, _broker, executor, _ = _make_executor(tmp_path, _successful_handler(calls))
    results = []
    for i in range(10):
        results.append(await executor.process_intent(_intent(idx=i, price=20.0), human_approved=True, actor="test"))
    executed = [r for r in results if r.get("executed")]
    assert len(executed) == 2
    assert all(r.get("executed") is False for r in results[2:])
    stats = db.get_daily_stats("approval")
    assert stats["spend_eur"] <= 40.0 + 1e-9
    assert stats["spend_eur"] == pytest.approx(40.0)
    assert calls.count("accept") == 2


@pytest.mark.asyncio
async def test_player_concentration_cap_blocks_second_buy(tmp_path: Path) -> None:
    calls: list[str] = []
    _cfg, db, _audit, _guardrails, _broker, executor, _ = _make_executor(tmp_path, _successful_handler(calls))
    first = await executor.process_intent(_intent(idx=1, price=20.0, player="same-player"), human_approved=True)
    second = await executor.process_intent(_intent(idx=2, price=10.0, player="same-player"), human_approved=True)
    assert first["executed"] is True
    assert second["executed"] is False
    assert any("Player concentration" in r for r in second.get("reasons", []))
    assert db.get_daily_stats("approval")["spend_eur"] == pytest.approx(20.0)


def test_two_concurrent_reservations_cannot_both_pass(tmp_path: Path) -> None:
    _cfg, db, _audit, guardrails, _ = _setup(tmp_path, max_budget_eur=25.0, max_daily_spend_eur=100.0, max_daily_trades=10)
    barrier = threading.Barrier(2)
    results: list[bool] = []
    lock = threading.Lock()

    def reserve(intent: TradeIntent, order_id: str) -> None:
        barrier.wait()
        decision = guardrails.reserve_live_order(intent, order_id=order_id)
        with lock:
            results.append(decision.allowed)

    threads = [
        threading.Thread(target=reserve, args=(_intent(idx=1, price=20.0, player="p-a"), "ord-a")),
        threading.Thread(target=reserve, args=(_intent(idx=2, price=20.0, player="p-b"), "ord-b")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results) == [False, True]
    stats = db.get_daily_stats("approval")
    assert stats["spend_eur"] == pytest.approx(20.0)


@pytest.mark.asyncio
async def test_buy_success_records_filled_order_and_open_position_with_season(tmp_path: Path) -> None:
    calls: list[str] = []
    _cfg, db, _audit, _guardrails, _broker, executor, _ = _make_executor(tmp_path, _successful_handler(calls))
    res = await executor.process_intent(_intent(idx=1, price=14.0, in_season=False), human_approved=True)
    assert res["executed"] is True
    with db.connect() as conn:
        order = dict(conn.execute("SELECT * FROM orders").fetchone())
        positions = [dict(r) for r in conn.execute("SELECT * FROM positions").fetchall()]
    assert order["status"] == "filled"
    assert order["external_id"] == "SingleSaleOffer:accepted-1"
    assert order["position_id"] == positions[0]["position_id"]
    assert len(positions) == 1 and positions[0]["status"] == "open"
    assert positions[0]["in_season"] == 0
    assert db.get_daily_stats("approval")["spend_eur"] == pytest.approx(14.0)


@pytest.mark.asyncio
async def test_bid_success_records_open_order_but_no_position(tmp_path: Path) -> None:
    calls: list[str] = []
    _cfg, db, _audit, _guardrails, _broker, executor, _ = _make_executor(tmp_path, _successful_handler(calls))
    res = await executor.process_intent(_intent(idx=2, price=12.0, action=TradeAction.BID_AUCTION), human_approved=True)
    assert res["executed"] is True
    with db.connect() as conn:
        order = dict(conn.execute("SELECT * FROM orders").fetchone())
        pos_count = conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
    assert order["status"] == "open"
    assert order["external_id"] == "TokenBid:bid-1"
    assert pos_count == 0
    assert db.get_daily_stats("approval")["spend_eur"] == pytest.approx(12.0)


@pytest.mark.asyncio
async def test_prepare_payload_errors_fail_and_release_reservation(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        q = body["query"]
        if "ConfigQuery" in q:
            return httpx.Response(200, json={"data": {"config": {"exchangeRate": {"id": "er-1"}}}})
        if "PrepareAcceptOffer" in q:
            calls.append("prepare")
            return httpx.Response(
                200, json={"data": {"prepareAcceptOffer": {"authorizations": [], "errors": [{"message": "offer gone"}]}}}
            )
        if q.strip().startswith("mutation AcceptOffer"):
            calls.append("accept")
        return httpx.Response(200, json={"data": {}})

    _cfg, db, _audit, _guardrails, _broker, executor, _ = _make_executor(tmp_path, handler)
    res = await executor.process_intent(_intent(idx=1, price=15.0), human_approved=True)
    assert res["executed"] is False
    assert "accept" not in calls
    with db.connect() as conn:
        order = dict(conn.execute("SELECT * FROM orders").fetchone())
    assert order["status"] == "failed"
    assert db.get_daily_stats("approval")["spend_eur"] == 0.0
    assert db.get_daily_stats("approval")["trade_count"] == 0


@pytest.mark.asyncio
async def test_final_payload_errors_fail_and_release_reservation(tmp_path: Path) -> None:
    calls: list[str] = []

    def final(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": {"acceptOffer": {"tokenOffer": None, "errors": [{"message": "insufficient funds"}]}}},
        )

    _cfg, db, _audit, _guardrails, _broker, executor, _ = _make_executor(
        tmp_path, _successful_handler(calls, final_response=final)
    )
    res = await executor.process_intent(_intent(idx=1, price=15.0), human_approved=True)
    assert res["executed"] is False
    with db.connect() as conn:
        order = dict(conn.execute("SELECT * FROM orders").fetchone())
        pos_count = conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
    assert order["status"] == "failed"
    assert pos_count == 0
    assert db.get_daily_stats("approval")["spend_eur"] == 0.0


@pytest.mark.asyncio
async def test_final_missing_external_id_is_unknown_keeps_reservation_trips_cb(tmp_path: Path) -> None:
    calls: list[str] = []

    def final(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"acceptOffer": {"tokenOffer": None, "errors": []}}})

    _cfg, db, _audit, _guardrails, _broker, executor, _ = _make_executor(
        tmp_path, _successful_handler(calls, final_response=final)
    )
    res = await executor.process_intent(_intent(idx=1, price=15.0), human_approved=True)
    assert res["executed"] is False
    assert res["status"] == "unknown"
    assert any("reconcile" in r.lower() for r in res.get("reasons", []))
    with db.connect() as conn:
        order = dict(conn.execute("SELECT * FROM orders").fetchone())
    assert order["status"] == "unknown"
    assert db.get_daily_stats("approval")["spend_eur"] == pytest.approx(15.0)
    assert int(db.get_circuit_breaker()["tripped"]) == 1


@pytest.mark.asyncio
async def test_final_network_and_5xx_are_unknown_without_retry(tmp_path: Path) -> None:
    for mode_kind in ("network", "500"):
        calls: list[str] = []

        def final(req: httpx.Request, kind: str = mode_kind) -> httpx.Response:
            if kind == "network":
                raise httpx.ConnectTimeout("timed out", request=req)
            return httpx.Response(500)

        subdir = tmp_path / mode_kind
        _cfg, db, _audit, _guardrails, _broker, executor, _ = _make_executor(
            subdir, _successful_handler(calls, final_response=final)
        )
        res = await executor.process_intent(_intent(idx=1, price=10.0), human_approved=True)
        assert res["executed"] is False
        assert res["status"] == "unknown"
        assert calls.count("accept") == 1  # never auto-retried
        assert int(db.get_circuit_breaker()["tripped"]) == 1
        with db.connect() as conn:
            order = dict(conn.execute("SELECT * FROM orders").fetchone())
        assert order["status"] == "unknown"
        assert db.get_daily_stats("approval")["spend_eur"] == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_kill_switch_rechecked_immediately_before_final_mutation(tmp_path: Path) -> None:
    calls: list[str] = []
    cfg_holder: dict[str, AgentConfig] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        q = body["query"]
        if "ConfigQuery" in q:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "config": {
                            "exchangeRate": {
                                "id": "er-1",
                                "rates": {"eth": {"eur": 1456.26, "sol": 26.3377}},
                            }
                        }
                    }
                },
            )
        if "PrepareAcceptOffer" in q:
            calls.append("prepare")
            cfg_holder["cfg"].kill_switch_file.write_text("STOP", encoding="utf-8")
            return httpx.Response(
                200,
                json={"data": {"prepareAcceptOffer": {"authorizations": [_valid_bank_auth()], "errors": []}}},
            )
        if q.strip().startswith("mutation AcceptOffer"):
            calls.append("accept")
            return httpx.Response(
                200, json={"data": {"acceptOffer": {"tokenOffer": {"id": "should-not-happen"}, "errors": []}}}
            )
        return httpx.Response(200, json={"data": {}})

    cfg, db, _audit, _guardrails, _broker, executor, _ = _make_executor(tmp_path, handler)
    cfg_holder["cfg"] = cfg
    res = await executor.process_intent(_intent(idx=1, price=10.0), human_approved=True)
    assert res["executed"] is False
    assert "accept" not in calls
    with db.connect() as conn:
        order = dict(conn.execute("SELECT * FROM orders").fetchone())
    assert order["status"] == "failed"
    assert db.get_daily_stats("approval")["spend_eur"] == 0.0


@pytest.mark.asyncio
async def test_circuit_breaker_rechecked_immediately_before_final_mutation(tmp_path: Path) -> None:
    calls: list[str] = []
    db_holder: dict[str, Database] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        q = body["query"]
        if "ConfigQuery" in q:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "config": {
                            "exchangeRate": {
                                "id": "er-1",
                                "rates": {"eth": {"eur": 1456.26, "sol": 26.3377}},
                            }
                        }
                    }
                },
            )
        if "PrepareAcceptOffer" in q:
            db_holder["db"].trip_circuit_breaker("manual")
            return httpx.Response(
                200,
                json={"data": {"prepareAcceptOffer": {"authorizations": [_valid_bank_auth()], "errors": []}}},
            )
        if q.strip().startswith("mutation AcceptOffer"):
            calls.append("accept")
        return httpx.Response(200, json={"data": {}})

    _cfg, db, _audit, _guardrails, _broker, executor, _ = _make_executor(tmp_path, handler)
    db_holder["db"] = db
    res = await executor.process_intent(_intent(idx=1, price=10.0), human_approved=True)
    assert res["executed"] is False
    assert "accept" not in calls
    assert db.get_daily_stats("approval")["spend_eur"] == 0.0


@pytest.mark.asyncio
async def test_pending_intent_expires_and_cannot_be_approved_twice(tmp_path: Path) -> None:
    calls: list[str] = []
    cfg, db, audit, _guardrails, _broker, executor, _ = _make_executor(tmp_path, _successful_handler(calls))

    expired_intent = _intent(idx=1, price=10.0)
    staged_exp = await executor.process_intent(expired_intent, human_approved=False)
    assert staged_exp["status"] == "pending_approval"
    old = (utc_now() - timedelta(minutes=11)).isoformat()
    with db.connect() as conn:
        conn.execute("UPDATE trade_intents SET created_at = ?, updated_at = ? WHERE intent_id = ?", (old, old, expired_intent.intent_id))
    exp_res = await approve_pending_intent(
        expired_intent.intent_id, f"APPROVE:{expired_intent.intent_id}", cfg, db, executor, audit
    )
    assert exp_res["executed"] is False
    assert exp_res["status"] == "expired"
    assert db.get_trade_intent(expired_intent.intent_id)["status"] == "expired"

    live_intent = _intent(idx=2, price=10.0)
    await executor.process_intent(live_intent, human_approved=False)
    phrase = f"APPROVE:{live_intent.intent_id}"
    r1, r2 = await asyncio.gather(
        approve_pending_intent(live_intent.intent_id, phrase, cfg, db, executor, audit),
        approve_pending_intent(live_intent.intent_id, phrase, cfg, db, executor, audit),
    )
    statuses = sorted([r1["status"], r2["status"]])
    assert statuses == ["executed_live", "invalid_state"]
    assert calls.count("accept") == 1


@pytest.mark.asyncio
async def test_graphql_client_never_retries_mutations_but_retries_queries(tmp_path: Path) -> None:
    cfg, db, _audit, _, _ = _setup(tmp_path)
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        calls.append(body["query"])
        if "RateLimited" in body["query"]:
            return httpx.Response(429, headers={"Retry-After": "0.01"})
        return httpx.Response(500)

    client = SorareGraphQLClient(cfg, db=db, transport=httpx.MockTransport(handler), sleep_fn=_no_sleep)

    with pytest.raises(SorareAPIError) as q_exc:
        await client.execute("query TestQuery { viewer { id } }")
    assert q_exc.value.status_code == 500
    assert len(calls) == 4  # query retried (initial + 3)

    calls.clear()
    with pytest.raises(SorareAPIError) as m_exc:
        await client.execute("mutation TestMutation { foo }")
    assert m_exc.value.status_code == 500
    assert len(calls) == 1  # mutation never retried

    calls.clear()
    with pytest.raises(SorareAPIError) as r_exc:
        await client.execute("mutation RateLimited { foo }")
    assert r_exc.value.status_code == 429
    assert len(calls) == 1
