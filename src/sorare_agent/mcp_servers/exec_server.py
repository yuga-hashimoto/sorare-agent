"""Execution MCP server (`sorare-exec`, stdio) — disabled by default via plugin manifest.

Enforces deterministic HardGuardrails, 3-mode separation (paper / approval / auto double lock),
and NEVER exposes raw private keys or tokens.
"""

from __future__ import annotations

import json
from typing import Any, Literal

try:
    from mcp.server.mcpserver import MCPServer as _BaseMCP
except ImportError:  # pragma: no cover - fallback for mcp v1
    from mcp.server.fastmcp import FastMCP as _BaseMCP  # type: ignore

from sorare_agent.api.graphql_client import SorareGraphQLClient
from sorare_agent.config import AgentConfig
from sorare_agent.context.base import parse_llm_signal_json
from sorare_agent.execution.executor import OrderExecutor
from sorare_agent.models import (
    MarketListing,
    Rarity,
    SupportedCurrency,
    TradeAction,
    TradeIntent,
)
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.safety.guardrails import HardGuardrails
from sorare_agent.secrets import redact_secrets
from sorare_agent.storage.db import Database
from sorare_agent.trading.paper_broker import PaperBroker
from sorare_agent.trading.valuation import evaluate_listing

mcp = _BaseMCP("sorare-exec")


def _safe_json(data: Any) -> str:
    return redact_secrets(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _build_runtime(*, with_exec_client: bool = False) -> tuple[AgentConfig, Database, AuditLogger, OrderExecutor]:
    cfg = AgentConfig.from_env()
    db = Database(cfg.db_path)
    audit = AuditLogger(db, cfg.audit_log_path)
    guardrails = HardGuardrails(cfg, db, audit)
    broker = PaperBroker(cfg, db, guardrails, audit)
    exec_client = SorareGraphQLClient(cfg, db=db, use_exec_credentials=True) if with_exec_client else None
    executor = OrderExecutor(cfg, db, guardrails, audit, broker, exec_client=exec_client)
    return cfg, db, audit, executor


@mcp.tool()
def record_news_signal(
    player_slug: str,
    confidence: float,
    catalyst_type: str,
    horizon_days: int,
    summary: str,
    price_impact_pct: float = 0.0,
    score_impact_pts: float = 0.0,
    source_url: str = "",
) -> str:
    """Persist a validated structured news/catalyst signal extracted from external research."""
    cfg, db, audit, _ = _build_runtime()
    signal = parse_llm_signal_json(
        {
            "player_slug": player_slug,
            "confidence": confidence,
            "catalyst_type": catalyst_type,
            "horizon_days": horizon_days,
            "price_impact_pct": price_impact_pct,
            "score_impact_pts": score_impact_pts,
            "summary": summary,
            "source_url": source_url,
        }
    )
    db.record_news_signal(signal)
    audit.log("news_signal_recorded", cfg.mode.value, "sorare-exec", "recorded", signal.model_dump())
    return _safe_json({"recorded": True, "signal": signal.model_dump()})


@mcp.tool()
async def submit_trade_intent(
    action: str,
    card_slug: str,
    player_slug: str,
    price_eur: float,
    market_median_eur: float | str = 0.0,
    market_floor_eur: float = 0.0,
    reason: str = "",
    rarity: str = "limited",
    asset_id: str = "",
    club_slug: str = "unknown",
    league_slug: str = "unknown",
    in_season: bool = True,
    offer_id: str | None = None,
    auction_id: str | None = None,
    expected_profit_eur: float = 0.0,
    expected_roi: float = 0.0,
    fee_eur: float = 0.0,
    strategy: str = "taker",
) -> str:
    """Submit a TradeIntent using fresh DB market evidence (caller price fields are ignored)."""
    # Support both old (median, floor, reason) and new (reason, ...) positional call styles
    if isinstance(market_median_eur, str) and not reason:
        reason = market_median_eur
        market_median_eur = 0.0
    _ = (market_median_eur, market_floor_eur, expected_profit_eur, expected_roi, fee_eur)
    strategy_norm = strategy.strip().lower()
    if strategy_norm not in ("taker", "maker"):
        return _safe_json({"executed": False, "status": "rejected", "reasons": ["Invalid strategy"]})
    strategy_lit: Literal["taker", "maker"] = "maker" if strategy_norm == "maker" else "taker"
    reason = reason or "MCP trade intent"
    cfg, db, _, executor = _build_runtime(with_exec_client=True)
    rarity_obj = Rarity(rarity.lower())
    max_age_hours = cfg.effective_max_evidence_age_hours
    evidence = db.get_market_evidence(
        player_slug,
        rarity_obj,
        bool(in_season),
        max_age_hours=max_age_hours,
    )
    reasons: list[str] = []
    if not evidence["sales"]:
        reasons.append(
            f"No fresh secondary sales evidence for {player_slug} ({rarity_obj.value}, in_season={bool(in_season)}) "
            f"within max evidence age {max_age_hours}h"
        )
    if evidence["floor"] is None:
        reasons.append(
            f"No fresh floor snapshot evidence for {player_slug} ({rarity_obj.value}, in_season={bool(in_season)}) "
            f"within max evidence age {max_age_hours}h"
        )
    if reasons:
        return _safe_json({"executed": False, "status": "rejected", "reasons": reasons})

    action_obj = TradeAction(action.upper())
    listing = MarketListing(
        listing_id=offer_id or auction_id or card_slug,
        listing_type="single_sale_offer" if action_obj == TradeAction.BUY_OFFER else "auction",
        card_slug=card_slug,
        asset_id=asset_id,
        player_slug=player_slug,
        player_name=player_slug,
        club_slug=club_slug,
        league_slug=league_slug,
        rarity=rarity_obj,
        in_season=bool(in_season),
        ask_price_eur=price_eur,
        currency=SupportedCurrency.EUR,
        floor_price_eur=float(evidence["floor"]),
    )
    valuation = evaluate_listing(
        listing,
        evidence["sales"],
        cfg,
        db.get_active_signals(player_slug),
        market_fee_bps=db.get_market_fee_bps(),
    )
    intent = TradeIntent(
        action=action_obj,
        strategy=strategy_lit,
        card_slug=card_slug,
        asset_id=asset_id,
        player_slug=player_slug,
        club_slug=club_slug,
        league_slug=league_slug,
        rarity=rarity_obj,
        price_eur=price_eur,
        currency=SupportedCurrency.EUR,
        in_season=bool(in_season),
        market_median_eur=valuation.median_sale_eur,
        market_floor_eur=float(evidence["floor"]),
        expected_profit_eur=valuation.net_expected_profit_eur,
        expected_roi=valuation.expected_roi,
        fee_eur=valuation.fee_eur,
        offer_id=offer_id,
        auction_id=auction_id,
        reason=reason,
    )
    res = await executor.process_intent(intent, human_approved=False, actor="mcp:sorare-exec")
    return _safe_json(res)


@mcp.tool()
def trigger_kill_switch(reason: str = "Manual emergency stop via MCP") -> str:
    """Create the STOP kill-switch file immediately halting all writes and live sends."""
    cfg, _, audit, _ = _build_runtime()
    cfg.kill_switch_file.write_text(f"STOPPED: {reason}\n", encoding="utf-8")
    audit.log("kill_switch_triggered", cfg.mode.value, "mcp:sorare-exec", "stopped", {"reason": reason})
    return _safe_json({"kill_switch_active": True, "path": str(cfg.kill_switch_file), "reason": reason})


@mcp.tool()
def get_pending_approvals() -> str:
    """List TradeIntents awaiting human approval in MODE=approval."""
    _, db, _, _ = _build_runtime()
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT intent_id, action, card_slug, player_slug, price_eur, expected_profit_eur, expected_roi, status, created_at "
            "FROM trade_intents WHERE status = 'pending_approval' ORDER BY created_at DESC LIMIT 25"
        ).fetchall()
    return _safe_json({"mode": AgentConfig.from_env().mode.value, "pending": [dict(r) for r in rows]})


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
