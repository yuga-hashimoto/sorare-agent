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
    floor_only: bool = False,
) -> dict[str, Any]:
    ref = now or utc_now()
    cutoff = ref - timedelta(hours=max_age_hours)
    fetch_state = db.get_market_fetch_state(player_slug, rarity, in_season)
    sales_fetched = _parse_optional_dt(fetch_state.get("sales_fetched_at"))
    floor_fetched = _parse_optional_dt(fetch_state.get("floor_fetched_at"))
    overall_fetched = _parse_optional_dt(fetch_state.get("fetched_at"))
    if sales_fetched is None:
        sales_fetched = overall_fetched
    if floor_fetched is None:
        floor_fetched = overall_fetched
    fresh = (
        sales_fetched is not None
        and floor_fetched is not None
        and sales_fetched >= cutoff
        and floor_fetched >= cutoff
    )
    if not fresh:
        return {
            "sales": [],
            "floor": None,
            "floor_observed_at": None,
            "latest_sale_at": None,
            "max_age_hours": max_age_hours,
            "fetched_at": fetch_state.get("fetched_at"),
            "fresh": False,
        }
    window_days = max(days, max_age_hours / 24.0)
    sales = [
        s
        for s in db.get_recent_sales(player_slug, rarity, in_season, days=window_days)
        if s.sold_at <= ref
    ]
    floor_row = db.get_latest_floor_observation(
        player_slug, rarity, in_season, floor_only=floor_only
    )
    floor: float | None = None
    floor_observed_at: str | None = None
    if floor_row:
        floor = float(floor_row["floor_price_eur"])
        floor_observed_at = str(floor_row["observed_at"])
    return {
        "sales": sales,
        "floor": floor,
        "floor_observed_at": floor_observed_at,
        "latest_sale_at": sales[0].sold_at.isoformat() if sales else None,
        "max_age_hours": max_age_hours,
        "fetched_at": fetch_state.get("fetched_at"),
        "fresh": True,
    }


def _parse_optional_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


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
