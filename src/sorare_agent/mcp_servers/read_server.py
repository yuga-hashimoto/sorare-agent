"""Read-only MCP server (`sorare-read`, stdio) for Antigravity analysis and monitoring.

Never accesses private keys, never mutates orders, and redacts any sensitive strings.
"""

from __future__ import annotations

import json
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer as _BaseMCP
except ImportError:  # pragma: no cover - fallback for mcp v1
    from mcp.server.fastmcp import FastMCP as _BaseMCP  # type: ignore

from sorare_agent.config import AgentConfig
from sorare_agent.gameplay.optimizer import optimize_lineups
from sorare_agent.models import CompetitionSpec, MarketListing, Position, Rarity
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.safety.guardrails import HardGuardrails
from sorare_agent.secrets import redact_secrets
from sorare_agent.storage.db import Database
from sorare_agent.trading.inventory import audit_inventory
from sorare_agent.trading.paper_broker import PaperBroker
from sorare_agent.trading.valuation import evaluate_listing

mcp = _BaseMCP("sorare-read")


def _safe_json(data: Any) -> str:
    return redact_secrets(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _deps() -> tuple[AgentConfig, Database, PaperBroker]:
    cfg = AgentConfig.from_env()
    db = Database(cfg.db_path)
    audit = AuditLogger(db, cfg.audit_log_path)
    guardrails = HardGuardrails(cfg, db, audit)
    broker = PaperBroker(cfg, db, guardrails, audit)
    return cfg, db, broker


@mcp.tool()
def get_system_status() -> str:
    """Return current mode, kill switch status, circuit breaker state, and daily risk stats."""
    cfg, db, _ = _deps()
    return _safe_json(
        {
            "mode": cfg.mode.value,
            "sport": cfg.sport,
            "rarity": cfg.rarity,
            "kill_switch_active": cfg.is_kill_switch_active,
            "auto_double_lock_open": cfg.is_auto_double_locked_open,
            "circuit_breaker": db.get_circuit_breaker(),
            "daily_stats": db.get_daily_stats(cfg.mode.value),
            "unresolved_orders": db.get_unresolved_orders(),
            "limits": {
                "max_budget_eur": cfg.max_budget_eur,
                "max_trade_eur": cfg.max_trade_eur,
                "max_daily_spend_eur": cfg.max_daily_spend_eur,
                "max_daily_trades": cfg.max_daily_trades,
                "max_daily_loss_eur": cfg.max_daily_loss_eur,
            },
        }
    )


@mcp.tool()
def search_recent_sales(
    player_slug: str, rarity: str = "limited", days: int = 30, in_season: bool = True
) -> str:
    """Fetch locally cached recent secondary market sales and latest floor for a player."""
    _, db, _ = _deps()
    r = Rarity(rarity.lower())
    sales = db.get_recent_sales(player_slug, r, in_season=in_season, days=days)
    floor = db.get_latest_floor(player_slug, r, in_season=in_season)
    return _safe_json(
        {
            "player_slug": player_slug,
            "rarity": r.value,
            "in_season": in_season,
            "days": days,
            "latest_floor_eur": floor,
            "sales_count": len(sales),
            "sales": [s.model_dump() for s in sales[:30]],
        }
    )


@mcp.tool()
def evaluate_market_candidate(
    card_slug: str,
    player_slug: str,
    ask_price_eur: float,
    floor_price_eur: float,
    rarity: str = "limited",
    listing_type: str = "single_sale_offer",
    in_season: bool = True,
) -> str:
    """Run deterministic EV, fee, FX spread, and liquidity filters on a candidate card listing."""
    cfg, db, _ = _deps()
    r = Rarity(rarity.lower())
    listing = MarketListing(
        listing_id=f"eval-{card_slug}",
        listing_type="auction" if listing_type == "auction" else "single_sale_offer",
        card_slug=card_slug,
        asset_id="",
        player_slug=player_slug,
        player_name=player_slug,
        rarity=r,
        in_season=in_season,
        ask_price_eur=ask_price_eur,
        floor_price_eur=floor_price_eur,
    )
    sales = db.get_recent_sales(player_slug, r, in_season=in_season, days=30)
    signals = db.get_active_signals(player_slug)
    result = evaluate_listing(listing, sales, cfg, signals, market_fee_bps=db.get_market_fee_bps())
    return _safe_json(result.model_dump())


@mcp.tool()
def get_paper_performance() -> str:
    """Return paper-trading P&L, win rate, profit factor, max drawdown, and open positions."""
    _, db, broker = _deps()
    return _safe_json(
        {
            "summary": broker.performance_summary(),
            "open_positions": db.get_open_positions("paper"),
            "recent_closed": db.get_closed_positions("paper")[:20],
        }
    )


@mcp.tool()
def get_inventory_audit() -> str:
    """Audit open inventory concentration, aging positions, and floor-crash stop-loss alerts."""
    cfg, db, _ = _deps()
    return _safe_json(audit_inventory(cfg, db))


@mcp.tool()
def get_player_news_signals(player_slug: str, max_age_days: int = 14) -> str:
    """List active structured news/catalyst signals stored for a player."""
    _, db, _ = _deps()
    signals = db.get_active_signals(player_slug, max_age_days=max_age_days)
    return _safe_json([s.model_dump() for s in signals])


@mcp.tool()
def optimize_owned_lineups(
    rarity: str = "limited",
    max_age: int | None = None,
    league_slug: str = "",
    score_cap_l15: float | None = None,
) -> str:
    """Optimize 5-card So5 lineups from owned cards in SQLite without duplicate assignments."""
    _, db, _ = _deps()
    r = Rarity(rarity.lower())
    cards = db.get_owned_cards(r)
    comp = CompetitionSpec(
        leaderboard_id="ad-hoc-leaderboard",
        slug=f"{r.value}-custom",
        display_name=f"{r.value.title()} Custom Competition",
        allowed_rarities=[r],
        max_age=max_age,
        allowed_leagues=[league_slug] if league_slug else [],
        score_cap_l15=score_cap_l15,
    )
    lineups = optimize_lineups(cards, [comp])
    return _safe_json(
        {
            "owned_cards_count": len(cards),
            "positions_available": {
                pos.value: sum(1 for c in cards if c.position == pos and not c.is_injured and not c.is_suspended)
                for pos in (Position.GOALKEEPER, Position.DEFENDER, Position.MIDFIELDER, Position.FORWARD)
            },
            "lineups": [lu.model_dump() for lu in lineups],
        }
    )


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
