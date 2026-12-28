"""Deterministic exit planning: target price, time repricing, stop-loss, max holding, lock dates."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sorare_agent.config import AgentConfig
from sorare_agent.models import ExitPlan, SaleRecord, utc_now
from sorare_agent.trading.valuation import recency_weighted_sales_median


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return _aware(value)
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return _aware(parsed)


def plan_exit(
    position: Mapping[str, Any],
    *,
    config: AgentConfig,
    recent_sales: list[SaleRecord],
    floor_eur: float | None,
    median_sale_eur: float | None = None,
    now: datetime | None = None,
) -> ExitPlan:
    ref = _aware(now or utc_now())
    position_id = str(position.get("position_id") or "")
    card_slug = str(position.get("card_slug") or "")
    player_slug = str(position.get("player_slug") or "")
    entry = float(position.get("entry_price_eur") or 0.0)
    target = float(position.get("target_exit_eur") or 0.0)
    floor = float(floor_eur if floor_eur is not None else (position.get("current_floor_eur") or entry))
    sellable_after = _parse_iso(position.get("sellable_after"))
    opened_at = _parse_iso(position.get("opened_at")) or ref

    if recent_sales:
        weighted = recency_weighted_sales_median(
            recent_sales, half_life_days=config.recency_half_life_days, now=ref
        )
    else:
        weighted = 0.0
    median = float(median_sale_eur) if median_sale_eur is not None else weighted
    if median <= 0:
        median = max(target, floor if floor > 0 else 0.01)
    if floor <= 0:
        floor = float(position.get("current_floor_eur") or median or entry or 0.01)
    if target <= 0:
        target = max(median, entry * 1.18 if entry > 0 else median)

    min_safe = round(max(median * config.min_listing_ratio_to_median, floor * 0.85), 4)

    if sellable_after is not None and ref < sellable_after:
        return ExitPlan(
            position_id=position_id,
            card_slug=card_slug,
            player_slug=player_slug,
            action="HOLD",
            should_list=False,
            target_price_eur=0.0,
            median_sale_eur=round(median, 4),
            floor_price_eur=round(floor, 4),
            min_safe_price_eur=min_safe,
            reason=f"Discount-credit lock: sellable_after {sellable_after.isoformat()} not reached",
            sellable_after=sellable_after,
        )

    held_days = max(0.0, (ref - opened_at).total_seconds() / 86400.0)
    stop_level = entry * (1.0 - config.stop_loss_floor_drop_pct)
    stop_hit = (floor <= stop_level and entry > 0) or (
        bool(recent_sales) and median <= stop_level and entry > 0
    )
    max_holding_hit = held_days >= config.max_holding_days

    intervals = int(held_days // config.exit_repricing_interval_days)
    repriced = target * (1.0 - config.exit_repricing_step_pct * intervals) if intervals > 0 else target

    if stop_hit:
        price = min_safe
        reason = (
            f"Stop-loss: floor €{floor:.2f} vs stop level €{stop_level:.2f}; "
            f"listing at safe minimum €{min_safe:.2f}"
        )
    elif max_holding_hit:
        price = min_safe
        reason = (
            f"Max holding {config.max_holding_days}d reached ({held_days:.1f}d); "
            f"listing at safe minimum €{min_safe:.2f}"
        )
    else:
        price = max(repriced, min_safe)
        if intervals > 0:
            reason = (
                f"Time-based repricing ({intervals} interval(s)): target €{repriced:.2f}, "
                f"guard floor €{min_safe:.2f}"
            )
        else:
            reason = f"Target exit €{price:.2f} (guard floor €{min_safe:.2f})"

    # Round up to cents so the mislisting guard is never undercut by rounding.
    safe_cents = math.ceil(min_safe * 100.0 - 1e-9) / 100.0
    price = max(round(price, 2), safe_cents)
    return ExitPlan(
        position_id=position_id,
        card_slug=card_slug,
        player_slug=player_slug,
        action="LIST_FOR_SALE",
        should_list=True,
        target_price_eur=price,
        median_sale_eur=round(median, 4),
        floor_price_eur=round(floor, 4),
        min_safe_price_eur=round(safe_cents, 4),
        reason=reason,
        sellable_after=sellable_after,
    )
