"""Tests that MCP exec server derives market evidence from DB and exposes no approval tool."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from sorare_agent import config as config_module
from sorare_agent.mcp_servers import exec_server
from sorare_agent.models import (
    SECONDARY_DEAL_TYPE,
    MarketListing,
    Rarity,
    SaleRecord,
    SupportedCurrency,
    utc_now,
)
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.storage.db import Database


class _CapturingExecutor:
    def __init__(self) -> None:
        self.intent = None

    async def process_intent(self, intent, *, human_approved=False, actor="strategy"):
        self.intent = intent
        return {"executed": False, "status": "pending_approval", "intent": intent.model_dump(mode="json")}


def _runtime(tmp_path: Path, *, age_days: float = 0.0):
    cfg = config_module.AgentConfig(
        db_path=tmp_path / "mcp.db",
        audit_log_path=tmp_path / "audit.jsonl",
        reports_dir=tmp_path / "reports",
        kill_switch_file=tmp_path / "STOP",
    )
    db = Database(cfg.db_path)
    audit = AuditLogger(db, cfg.audit_log_path)
    executor = _CapturingExecutor()
    when = utc_now() - timedelta(days=age_days)
    for i, price in enumerate([15.0, 16.0, 17.0, 18.0]):
        db.record_sale(
            SaleRecord(
                sale_id=f"s-{age_days}-{i}",
                player_slug="kubo",
                card_slug=f"kubo-{i}",
                rarity=Rarity.LIMITED,
                price_eur=price,
                currency=SupportedCurrency.EUR,
                deal_type=SECONDARY_DEAL_TYPE,
                in_season=True,
                sold_at=when,
            )
        )
    db.record_listing(
        MarketListing(
            listing_id="floor-offer",
            listing_type="single_sale_offer",
            card_slug="kubo-floor",
            asset_id="a",
            player_slug="kubo",
            player_name="Kubo",
            rarity=Rarity.LIMITED,
            in_season=True,
            ask_price_eur=14.0,
            floor_price_eur=13.0,
        )
    )
    db.record_market_fetch("kubo", Rarity.LIMITED, True, fetched_at=when)
    # Backdate snapshot for stale test
    if age_days:
        with db.connect() as conn:
            conn.execute("UPDATE card_snapshots SET observed_at = ?", (when.isoformat(),))
            conn.execute("UPDATE market_sales SET sold_at = ?", (when.isoformat(),))
    return cfg, db, audit, executor


@pytest.mark.asyncio
async def test_submit_trade_intent_ignores_caller_market_fields_and_uses_fresh_db(tmp_path: Path, monkeypatch) -> None:
    cfg, db, audit, executor = _runtime(tmp_path)
    monkeypatch.setattr(exec_server, "_build_runtime", lambda **kwargs: (cfg, db, audit, executor))

    raw = await exec_server.submit_trade_intent(
        action="BUY_OFFER",
        card_slug="kubo-target",
        player_slug="kubo",
        price_eur=12.0,
        market_median_eur=999.0,
        market_floor_eur=888.0,
        expected_profit_eur=777.0,
        expected_roi=0.99,
        fee_eur=0.0,
        reason="llm proposal",
        offer_id="SingleSaleOffer:target",
    )
    payload = json.loads(raw)
    assert payload["status"] == "pending_approval"
    intent = executor.intent
    assert intent is not None
    assert intent.market_median_eur == pytest.approx(16.5)
    assert intent.market_floor_eur == pytest.approx(13.0)
    assert intent.expected_profit_eur != 777.0
    assert intent.expected_roi != 0.99
    assert intent.market_median_eur != 999.0


@pytest.mark.asyncio
async def test_submit_trade_intent_rejects_when_evidence_is_missing_or_stale(tmp_path: Path, monkeypatch) -> None:
    cfg, db, audit, executor = _runtime(tmp_path, age_days=10.0)
    monkeypatch.setattr(exec_server, "_build_runtime", lambda **kwargs: (cfg, db, audit, executor))
    cfg.max_evidence_age_hours = 24.0
    raw = await exec_server.submit_trade_intent(
        action="BUY_OFFER",
        card_slug="kubo-target",
        player_slug="kubo",
        price_eur=12.0,
        market_median_eur=999.0,
        market_floor_eur=888.0,
        reason="llm proposal",
        offer_id="SingleSaleOffer:target",
    )
    payload = json.loads(raw)
    assert payload["executed"] is False
    assert payload["status"] in ("rejected", "blocked")
    assert executor.intent is None
    assert any("evidence" in r.lower() or "fresh" in r.lower() or "stale" in r.lower() for r in payload.get("reasons", []))


def test_exec_server_has_no_approve_tool() -> None:
    assert not hasattr(exec_server, "approve_pending_intent")
    source = (Path(exec_server.__file__)).read_text(encoding="utf-8")
    assert "def approve_pending_intent" not in source
