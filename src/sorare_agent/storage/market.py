"""Fresh market-evidence lookup combining secondary sales and season-keyed floors."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sorare_agent.models import CompetitionSpec, Rarity, utc_now


def fresh_market_evidence(
    db: Any,
    player_slug: str,
    rarity: Rarity,
    in_season: bool,
    *,
    max_age_hours: float,
    days: float = 30,
    now: datetime | None = None,
) -> dict[str, Any]:
    ref = now or utc_now()
    cutoff = ref - timedelta(hours=max_age_hours)
    window_days = max(days, max_age_hours / 24.0)
    sales = [
        s
        for s in db.get_recent_sales(player_slug, rarity, in_season, days=window_days)
        if s.sold_at >= cutoff
    ]
    floor_row = db.get_latest_floor_observation(player_slug, rarity, in_season)
    floor: float | None = None
    floor_observed_at: str | None = None
    if floor_row:
        observed = datetime.fromisoformat(str(floor_row["observed_at"]))
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=UTC)
        if observed >= cutoff:
            floor = float(floor_row["floor_price_eur"])
            floor_observed_at = str(floor_row["observed_at"])
    return {
        "sales": sales,
        "floor": floor,
        "floor_observed_at": floor_observed_at,
        "latest_sale_at": sales[0].sold_at.isoformat() if sales else None,
        "max_age_hours": max_age_hours,
    }


def save_competitions(db: Any, competitions: list[CompetitionSpec]) -> None:
    now = utc_now().isoformat()
    with db.connect() as conn:
        conn.execute("DELETE FROM competitions")
        for comp in competitions:
            conn.execute(
                """
                INSERT OR REPLACE INTO competitions
                    (leaderboard_id, slug, display_name, payload_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (comp.leaderboard_id, comp.slug, comp.display_name, comp.model_dump_json(), now),
            )


def get_competitions(db: Any) -> list[CompetitionSpec]:
    with db.connect() as conn:
        rows = conn.execute("SELECT payload_json FROM competitions ORDER BY rowid ASC").fetchall()
    return [CompetitionSpec.model_validate_json(r["payload_json"]) for r in rows]
