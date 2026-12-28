"""Order reconciliation helpers (unknown and crashed submitting orders)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sorare_agent.models import utc_now


def _parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def get_unresolved_orders(db: Any) -> list[dict[str, Any]]:
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT order_id, intent_id, mode, action, card_slug, player_slug, rarity,
                   price_eur, status, created_at, external_id, error_message
            FROM orders
            WHERE status IN ('submitting', 'unknown')
            ORDER BY created_at ASC
            """
        ).fetchall()
    return [dict(r) for r in rows]


def resolve_unknown_order(
    db: Any,
    order_id: str,
    outcome: str,
    *,
    target_exit_eur: float | None = None,
    current_floor_eur: float | None = None,
    min_submitting_age_minutes: float = 10.0,
    now: datetime | None = None,
    asset_id: str = "",
) -> dict[str, Any]:
    if outcome not in ("filled", "failed"):
        raise ValueError("outcome must be 'filled' or 'failed'")
    row = db.get_order(order_id)
    if row is None:
        return {"resolved": False, "status": "not_found", "reasons": [f"Order '{order_id}' not found"]}
    status = row["status"]
    if status == "submitting":
        ref = now or utc_now()
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=UTC)
        age = ref - _parse_iso(str(row["created_at"]))
        if age < timedelta(minutes=min_submitting_age_minutes):
            return {
                "resolved": False,
                "status": "invalid_state",
                "reasons": [
                    (
                        f"Order '{order_id}' is still fresh submitting ({age.total_seconds() / 60:.1f}m old); "
                        f"wait at least {min_submitting_age_minutes} minutes before reconciling"
                    )
                ],
            }
    elif status != "unknown":
        return {
            "resolved": False,
            "status": "invalid_state",
            "reasons": [
                f"Order '{order_id}' has status '{status}', expected 'unknown' or stale 'submitting'"
            ],
        }
    if outcome == "failed":
        db.mark_order_failed(order_id, "reconciled failed by human")
        return {"resolved": True, "status": "failed", "order_id": order_id}
    price = float(row["price_eur"])
    if row["action"] == "BUY_OFFER":
        position_id = db.finalize_buy_order(
            order_id,
            row["external_id"],
            target_exit_eur=target_exit_eur or round(price * 1.18, 4),
            current_floor_eur=current_floor_eur or price,
            asset_id=asset_id,
        )
        return {
            "resolved": True,
            "status": "filled",
            "order_id": order_id,
            "position_id": position_id,
        }
    db.mark_order_open(order_id, row["external_id"])
    return {"resolved": True, "status": "open", "order_id": order_id}
