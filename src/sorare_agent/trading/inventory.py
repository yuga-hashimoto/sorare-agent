"""Inventory monitoring: holding period limits, concentration checks, and floor-drop alerts."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any

from sorare_agent.config import AgentConfig
from sorare_agent.models import utc_now
from sorare_agent.storage.db import Database


def audit_inventory(
    config: AgentConfig,
    db: Database,
    mode: str | None = None,
    as_of: datetime | None = None,
) -> dict[str, Any]:
    """Inspect open positions for aging inventory, concentration breaches, and stop-loss alerts."""
    target_mode = mode or config.mode.value
    now = as_of or utc_now()
    positions = db.get_open_positions(target_mode)

    by_player: dict[str, float] = defaultdict(float)
    by_club: dict[str, float] = defaultdict(float)
    by_league: dict[str, float] = defaultdict(float)
    alerts: list[dict[str, Any]] = []

    for pos in positions:
        entry = float(pos["entry_price_eur"])
        floor = float(pos["current_floor_eur"])
        opened_at = datetime.fromisoformat(pos["opened_at"])
        held_days = (now - opened_at).total_seconds() / 86400.0

        by_player[pos["player_slug"]] += entry
        by_club[pos["club_slug"]] += entry
        by_league[pos["league_slug"]] += entry

        drop_pct = (entry - floor) / entry if entry > 0 else 0.0
        if drop_pct >= config.stop_loss_floor_drop_pct:
            alerts.append(
                {
                    "severity": "high",
                    "type": "floor_crash_stop_loss",
                    "position_id": pos["position_id"],
                    "card_slug": pos["card_slug"],
                    "message": f"Floor dropped {drop_pct:.1%} (€{entry:.2f} -> €{floor:.2f}); review exit",
                }
            )
        if held_days >= config.max_holding_days * 0.8:
            alerts.append(
                {
                    "severity": "medium",
                    "type": "holding_period_warning",
                    "position_id": pos["position_id"],
                    "card_slug": pos["card_slug"],
                    "message": f"Held {held_days:.1f}d (limit {config.max_holding_days}d); consider repricing",
                }
            )

    for slug, exp in by_player.items():
        if exp > config.max_per_player_eur:
            alerts.append(
                {"severity": "high", "type": "player_concentration", "slug": slug, "exposure_eur": round(exp, 2)}
            )
    for slug, exp in by_club.items():
        if slug != "unknown" and exp > config.max_per_club_eur:
            alerts.append(
                {"severity": "medium", "type": "club_concentration", "slug": slug, "exposure_eur": round(exp, 2)}
            )
    for slug, exp in by_league.items():
        if slug != "unknown" and exp > config.max_per_league_eur:
            alerts.append(
                {"severity": "medium", "type": "league_concentration", "slug": slug, "exposure_eur": round(exp, 2)}
            )

    return {
        "mode": target_mode,
        "open_count": len(positions),
        "total_exposure_eur": round(sum(float(p["entry_price_eur"]) for p in positions), 2),
        "exposure_by_player": {k: round(v, 2) for k, v in by_player.items()},
        "exposure_by_club": {k: round(v, 2) for k, v in by_club.items()},
        "exposure_by_league": {k: round(v, 2) for k, v in by_league.items()},
        "alerts": alerts,
    }
