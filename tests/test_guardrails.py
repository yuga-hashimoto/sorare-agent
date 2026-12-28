"""Tests for deterministic hard guardrails, kill switch, mislisting guard, and 3-mode double lock."""

from __future__ import annotations

from pathlib import Path

from sorare_agent.config import AUTO_CONFIRM_PHRASE, AgentConfig, ExecutionMode
from sorare_agent.models import TradeAction, TradeIntent, utc_now
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.safety.guardrails import HardGuardrails
from sorare_agent.storage.db import Database


def _setup(tmp_path: Path, **cfg_kwargs) -> tuple[AgentConfig, Database, HardGuardrails]:
    cfg = AgentConfig(
        db_path=tmp_path / "test.db",
        audit_log_path=tmp_path / "audit.jsonl",
        kill_switch_file=tmp_path / "STOP",
        **cfg_kwargs,
    )
    db = Database(cfg.db_path)
    audit = AuditLogger(db, cfg.audit_log_path)
    return cfg, db, HardGuardrails(cfg, db, audit)


def _buy_intent(price: float = 15.0, median: float = 18.0, floor: float = 16.0, player: str = "p1") -> TradeIntent:
    return TradeIntent(
        action=TradeAction.BUY_OFFER,
        card_slug=f"{player}-2026-limited-1",
        asset_id="0x123",
        player_slug=player,
        club_slug="club-a",
        league_slug="laliga",
        price_eur=price,
        market_median_eur=median,
        market_floor_eur=floor,
        expected_profit_eur=2.5,
        expected_roi=0.16,
        fee_eur=0.9,
        offer_id="SingleSaleOffer:1",
        reason="Test buy",
    )


def test_blocks_order_above_single_trade_cap(tmp_path: Path) -> None:
    _, _, guard = _setup(tmp_path, max_trade_eur=20.0)
    decision = guard.evaluate_trade(_buy_intent(price=21.5, median=24.0, floor=22.0))
    assert decision.allowed is False
    assert any("max single trade limit" in r for r in decision.reasons)


def test_blocks_mislisting_below_median_floor(tmp_path: Path) -> None:
    _, _, guard = _setup(tmp_path, min_listing_ratio_to_median=0.80)
    sell = TradeIntent(
        action=TradeAction.LIST_FOR_SALE,
        card_slug="p1-2026-limited-1",
        asset_id="0x123",
        player_slug="p1",
        price_eur=10.0,  # far below 80% of €20 median (€16)
        market_median_eur=20.0,
        market_floor_eur=18.0,
        reason="Accidental typo listing",
    )
    decision = guard.evaluate_trade(sell)
    assert decision.allowed is False
    assert any("Mislisting guard" in r for r in decision.reasons)


def test_blocks_when_daily_loss_limit_reached(tmp_path: Path) -> None:
    _, db, guard = _setup(tmp_path, max_daily_loss_eur=15.0)
    now = utc_now().isoformat()
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO positions (
                position_id, mode, card_slug, player_slug, club_slug, league_slug, rarity,
                entry_price_eur, entry_fee_eur, target_exit_eur, current_floor_eur, status,
                opened_at, closed_at, exit_price_eur, exit_fee_eur, realized_pnl_eur
            ) VALUES ('pos-loss', 'paper', 'c1', 'p-lost', 'club-z', 'ligue1', 'limited',
                      20.0, 0.3, 24.0, 4.0, 'closed', ?, ?, 4.0, 0.2, -16.5)
            """,
            (now, now),
        )
    decision = guard.evaluate_trade(_buy_intent(price=12.0))
    assert decision.allowed is False
    assert any("drawdown stop" in r for r in decision.reasons)


def test_kill_switch_blocks_everything(tmp_path: Path) -> None:
    cfg, _, guard = _setup(tmp_path)
    cfg.kill_switch_file.write_text("STOP", encoding="utf-8")
    decision = guard.evaluate_trade(_buy_intent(price=10.0))
    assert decision.allowed is False
    assert any("Kill switch active" in r for r in decision.reasons)


def test_paper_mode_physically_blocks_live_send(tmp_path: Path) -> None:
    _, _, guard = _setup(tmp_path, mode=ExecutionMode.PAPER)
    decision = guard.evaluate_trade(_buy_intent(price=12.0), is_live_send=True, human_approved=True)
    assert decision.allowed is False
    assert any("MODE=paper physically blocks" in r for r in decision.reasons)


def test_approval_mode_requires_human_approval(tmp_path: Path) -> None:
    _, _, guard = _setup(tmp_path, mode=ExecutionMode.APPROVAL)
    denied = guard.evaluate_trade(_buy_intent(price=12.0), is_live_send=True, human_approved=False)
    assert denied.allowed is False
    assert denied.requires_human_approval is True

    allowed = guard.evaluate_trade(_buy_intent(price=12.0), is_live_send=True, human_approved=True)
    assert allowed.allowed is True


def test_auto_mode_requires_double_lock_phrase(tmp_path: Path) -> None:
    _, _, guard_locked = _setup(tmp_path, mode=ExecutionMode.AUTO, confirm_auto_trading="")
    blocked = guard_locked.evaluate_trade(_buy_intent(price=12.0), is_live_send=True)
    assert blocked.allowed is False
    assert any("double-lock" in r for r in blocked.reasons)

    _, _, guard_open = _setup(tmp_path, mode=ExecutionMode.AUTO, confirm_auto_trading=AUTO_CONFIRM_PHRASE)
    blocked_readiness = guard_open.evaluate_trade(_buy_intent(price=12.0), is_live_send=True)
    assert blocked_readiness.allowed is False
    assert any("readiness" in r.lower() for r in blocked_readiness.reasons)


def test_circuit_breaker_blocks_after_trip(tmp_path: Path) -> None:
    _, db, guard = _setup(tmp_path)
    db.trip_circuit_breaker("5 consecutive 500 errors")
    decision = guard.evaluate_trade(_buy_intent(price=12.0))
    assert decision.allowed is False
    assert any("Circuit breaker tripped" in r for r in decision.reasons)
