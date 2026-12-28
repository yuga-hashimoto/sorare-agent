"""Tests for human-only approval/reconcile CLI paths and the agent safety hook."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sorare_agent import cli
from sorare_agent.config import AgentConfig, ExecutionMode
from sorare_agent.models import (
    TradeAction,
    TradeIntent,
    utc_now,
)
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.safety.guardrails import HardGuardrails
from sorare_agent.storage.db import Database
from sorare_agent.trading.paper_broker import PaperBroker


class _FakeStdin:
    def __init__(self, is_tty: bool) -> None:
        self._is_tty = is_tty

    def isatty(self) -> bool:
        return self._is_tty


def _create_staged_intent(tmp_path: Path) -> tuple[AgentConfig, Database, AuditLogger, HardGuardrails, PaperBroker]:
    cfg = AgentConfig(
        mode=ExecutionMode.APPROVAL,
        db_path=tmp_path / "cli.db",
        audit_log_path=tmp_path / "audit.jsonl",
        reports_dir=tmp_path / "reports",
        kill_switch_file=tmp_path / "STOP",
    )
    db = Database(cfg.db_path)
    audit = AuditLogger(db, cfg.audit_log_path)
    guardrails = HardGuardrails(cfg, db, audit)
    broker = PaperBroker(cfg, db, guardrails, audit)
    intent = TradeIntent(
        action=TradeAction.BUY_OFFER,
        card_slug="p1-2026-limited-1",
        asset_id="a1",
        player_slug="p1",
        price_eur=10.0,
        market_median_eur=12.0,
        market_floor_eur=11.0,
        offer_id="SingleSaleOffer:1",
        reason="staged",
    )
    db.save_trade_intent(intent, status="pending_approval", mode="approval")
    return cfg, db, audit, guardrails, broker


class _RecordingExecutor:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.calls = 0
        self.exec_client = None

    async def process_intent(self, intent, *, human_approved=False, actor="strategy"):
        self.calls += 1
        self.db.update_intent_status(intent.intent_id, "executed_live")
        return {"executed": True, "status": "executed_live", "external_id": "ext-1"}


def test_cli_approve_has_no_confirm_phrase_flag() -> None:
    parser = cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["approve", "id-1", "--confirm-phrase", "APPROVE:id-1"])


def _patch_bootstrap(monkeypatch, cfg, db, audit, guardrails, broker, executor) -> None:
    monkeypatch.setattr(
        cli,
        "_bootstrap",
        lambda env_file=None, with_exec_client=False: (cfg, db, audit, guardrails, broker, executor),
    )


def test_cli_approve_non_tty_refuses_and_tty_prompts_phrase(tmp_path: Path, monkeypatch, capsys) -> None:
    cfg, db, audit, guardrails, broker = _create_staged_intent(tmp_path)
    executor = _RecordingExecutor(db)
    _patch_bootstrap(monkeypatch, cfg, db, audit, guardrails, broker, executor)
    db.get_trade_intent("x")
    pending = db._pending_intent_ids() if hasattr(db, "_pending_intent_ids") else None
    if pending is None:
        with db.connect() as conn:
            intent_id = conn.execute("SELECT intent_id FROM trade_intents LIMIT 1").fetchone()[0]
    else:
        intent_id = pending[0]

    monkeypatch.setattr("sys.stdin", _FakeStdin(False))
    cli.main(["approve", intent_id])
    out = json.loads(capsys.readouterr().out)
    assert out["executed"] is False
    assert out["status"] == "rejected"
    assert executor.calls == 0

    monkeypatch.setattr("sys.stdin", _FakeStdin(True))
    monkeypatch.setattr("builtins.input", lambda prompt="": f"APPROVE:{intent_id}")
    cli.main(["approve", intent_id])
    out = json.loads(capsys.readouterr().out)
    assert out["executed"] is True
    assert executor.calls == 1


def test_cli_lineup_check_approved_requires_tty_and_prompt(tmp_path: Path, monkeypatch, capsys) -> None:
    cfg, db, audit, guardrails, broker = _create_staged_intent(tmp_path)
    executor = _RecordingExecutor(db)
    _patch_bootstrap(monkeypatch, cfg, db, audit, guardrails, broker, executor)
    called = {"n": 0}

    async def fake_lineup(*args, **kwargs):
        called["n"] += 1
        return {"lineups": []}

    monkeypatch.setattr(cli, "run_lineup_check", fake_lineup)
    monkeypatch.setattr("sys.stdin", _FakeStdin(False))
    cli.main(["lineup-check", "--approved"])
    out = json.loads(capsys.readouterr().out)
    assert out["executed"] is False
    assert called["n"] == 0

    monkeypatch.setattr("sys.stdin", _FakeStdin(True))
    monkeypatch.setattr("builtins.input", lambda prompt="": "APPROVE_LIVE_LINEUP")
    cli.main(["lineup-check", "--approved"])
    assert called["n"] == 1


def _make_unknown_order(db: Database) -> str:
    now = utc_now().isoformat()
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO orders (
                order_id, intent_id, mode, action, card_slug, player_slug, club_slug, league_slug,
                rarity, price_eur, fee_eur, slippage_eur, status, created_at, in_season
            ) VALUES ('unknown-ord-1', 'intent-1', 'approval', 'BUY_OFFER', 'card-1', 'p1', 'club-1', 'lg-1',
                      'limited', 12.0, 0.0, 0.0, 'unknown', ?, 1)
            """,
            (now,),
        )
    return "unknown-ord-1"


def test_cli_reconcile_requires_tty_and_resolves_filled_and_failed(tmp_path: Path, monkeypatch, capsys) -> None:
    cfg, db, audit, guardrails, broker = _create_staged_intent(tmp_path)
    executor = _RecordingExecutor(db)
    _patch_bootstrap(monkeypatch, cfg, db, audit, guardrails, broker, executor)
    order_id = _make_unknown_order(db)

    monkeypatch.setattr("sys.stdin", _FakeStdin(False))
    cli.main(["reconcile", order_id, "--outcome", "failed"])
    out = json.loads(capsys.readouterr().out)
    assert out["resolved"] is False
    with db.connect() as conn:
        assert conn.execute("SELECT status FROM orders WHERE order_id = ?", (order_id,)).fetchone()[0] == "unknown"

    monkeypatch.setattr("sys.stdin", _FakeStdin(True))
    cli.main(["reconcile", order_id, "--outcome", "filled"])
    out = json.loads(capsys.readouterr().out)
    assert out["resolved"] is True
    with db.connect() as conn:
        order = conn.execute("SELECT status, position_id FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        pos = conn.execute("SELECT * FROM positions WHERE position_id = ?", (order["position_id"],)).fetchone()
    assert order["status"] == "filled"
    assert pos is not None and pos["status"] == "open"
    assert pos["in_season"] == 1

    # Failed outcome on another unknown order releases reservation
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO orders (
                order_id, intent_id, mode, action, card_slug, player_slug, club_slug, league_slug,
                rarity, price_eur, fee_eur, slippage_eur, status, created_at, in_season
            ) VALUES ('unknown-ord-2', 'intent-2', 'approval', 'BUY_OFFER', 'card-2', 'p2', 'club-2', 'lg-2',
                      'limited', 15.0, 0.0, 0.0, 'unknown', ?, 1)
            """,
            (utc_now().isoformat(),),
        )
    cli.main(["reconcile", "unknown-ord-2", "--outcome", "failed"])
    capsys.readouterr()
    with db.connect() as conn:
        assert conn.execute("SELECT status FROM orders WHERE order_id = 'unknown-ord-2'").fetchone()[0] == "failed"
    stats = db.get_daily_stats("approval")
    assert stats["spend_eur"] == pytest.approx(12.0)
