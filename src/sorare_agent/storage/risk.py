"""Shared risk-exposure calculations over the live/paper order and position pools."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from sorare_agent.models import utc_now

LIVE_MODES = ("approval", "auto")


def pool_modes(mode: str) -> tuple[str, ...]:
    if mode in ("approval", "auto", "live"):
        return LIVE_MODES
    return (mode,)


def risk_items(conn: sqlite3.Connection, mode: str) -> list[dict[str, Any]]:
    modes = pool_modes(mode)
    placeholders = ",".join("?" for _ in modes)
    order_rows = conn.execute(
        f"""
        SELECT * FROM orders
        WHERE mode IN ({placeholders})
          AND action IN ('BUY_OFFER', 'BID_AUCTION')
          AND (
              status IN ('submitting', 'unknown', 'open')
              OR (status = 'filled' AND (position_id IS NULL OR position_id = ''))
          )
        """,
        modes,
    ).fetchall()
    position_rows = conn.execute(
        f"SELECT * FROM positions WHERE mode IN ({placeholders}) AND status = 'open'",
        modes,
    ).fetchall()
    items: list[dict[str, Any]] = []
    for r in order_rows:
        items.append(
            {
                "kind": "order",
                "id": r["order_id"],
                "amount": float(r["price_eur"]) + float(r["fee_eur"] or 0.0),
                "created_at": str(r["created_at"]),
                "player_slug": str(r["player_slug"]),
                "club_slug": str(r["club_slug"]),
                "league_slug": str(r["league_slug"]),
            }
        )
    for r in position_rows:
        items.append(
            {
                "kind": "position",
                "id": r["position_id"],
                "amount": float(r["entry_price_eur"]) + float(r["entry_fee_eur"] or 0.0),
                "created_at": str(r["opened_at"]),
                "player_slug": str(r["player_slug"]),
                "club_slug": str(r["club_slug"]),
                "league_slug": str(r["league_slug"]),
            }
        )
    return items


def compute_daily_stats(
    conn: sqlite3.Connection, mode: str, day_utc: datetime | None = None
) -> dict[str, float | int]:
    ref = day_utc or utc_now()
    day_start = ref.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    modes = pool_modes(mode)
    items = risk_items(conn, mode)
    placeholders = ",".join("?" for _ in modes)
    daily_order_rows = conn.execute(
        f"""
        SELECT price_eur FROM orders
        WHERE mode IN ({placeholders})
          AND action IN ('BUY_OFFER', 'BID_AUCTION')
          AND status IN ('submitting', 'unknown', 'open', 'filled', 'settled')
          AND created_at >= ?
        """,
        (*modes, day_start),
    ).fetchall()
    realized_row = conn.execute(
        f"""
        SELECT COALESCE(SUM(realized_pnl_eur), 0.0) AS realized_pnl
        FROM positions
        WHERE mode IN ({placeholders}) AND status = 'closed' AND closed_at >= ?
        """,
        (*modes, day_start),
    ).fetchone()
    open_row = conn.execute(
        f"""
        SELECT COALESCE(SUM(current_floor_eur - (entry_price_eur + entry_fee_eur)), 0.0) AS unrealized_pnl
        FROM positions
        WHERE mode IN ({placeholders}) AND status = 'open'
        """,
        modes,
    ).fetchone()
    realized_pnl = float(realized_row["realized_pnl"])
    unrealized_pnl = float(open_row["unrealized_pnl"])
    daily_net_pnl = realized_pnl + min(0.0, unrealized_pnl)
    daily_loss = max(0.0, -daily_net_pnl)
    return {
        "trade_count": len(daily_order_rows),
        "spend_eur": sum(float(row["price_eur"]) for row in daily_order_rows),
        "deployed_eur": sum(float(it["amount"]) for it in items),
        "realized_pnl_eur": realized_pnl,
        "unrealized_pnl_eur": unrealized_pnl,
        "daily_loss_eur": daily_loss,
    }


def compute_concentration_exposure(conn: sqlite3.Connection, mode: str) -> dict[str, Any]:
    items = risk_items(conn, mode)
    by_player: dict[str, float] = {}
    by_club: dict[str, float] = {}
    by_league: dict[str, float] = {}
    for it in items:
        amount = float(it["amount"])
        by_player[it["player_slug"]] = by_player.get(it["player_slug"], 0.0) + amount
        by_club[it["club_slug"]] = by_club.get(it["club_slug"], 0.0) + amount
        by_league[it["league_slug"]] = by_league.get(it["league_slug"], 0.0) + amount
    return {
        "by_player": by_player,
        "by_club": by_club,
        "by_league": by_league,
        "total_eur": sum(float(it["amount"]) for it in items),
    }
