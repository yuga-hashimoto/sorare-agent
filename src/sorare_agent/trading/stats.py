"""Deterministic statistical helpers: clustered bootstrap and drawdown."""

from __future__ import annotations

import random
from collections.abc import Sequence
from datetime import datetime
from typing import Any


def percentile(sorted_values: Sequence[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    rank = pct * (len(sorted_values) - 1)
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    frac = rank - low
    return float(sorted_values[low]) * (1.0 - frac) + float(sorted_values[high]) * frac


def max_drawdown(values: Sequence[float]) -> float:
    equity = 0.0
    peak = 0.0
    worst = 0.0
    for value in values:
        equity += float(value)
        peak = max(peak, equity)
        worst = max(worst, peak - equity)
    return round(worst, 4)


def clustered_bootstrap_ci(
    trades: Sequence[dict[str, Any]],
    *,
    value_key: str = "net_pnl_eur",
    player_key: str = "player_slug",
    time_key: str = "entry_at",
    resamples: int = 1000,
    seed: int = 42,
    confidence: float = 0.95,
) -> tuple[float, float]:
    """Bootstrap 95% CI of mean profit per trade, resampling by player-week blocks."""
    if not trades:
        return 0.0, 0.0
    blocks: dict[tuple[str, str], list[float]] = {}
    for trade in trades:
        player = str(trade.get(player_key) or "unknown")
        raw_time = trade.get(time_key)
        week = "unknown"
        if isinstance(raw_time, datetime):
            iso = raw_time.isocalendar()
            week = f"{iso.year}-{iso.week:02d}"
        elif raw_time:
            try:
                parsed = datetime.fromisoformat(str(raw_time))
                iso = parsed.isocalendar()
                week = f"{iso.year}-{iso.week:02d}"
            except ValueError:
                week = str(raw_time)[:10]
        blocks.setdefault((player, week), []).append(float(trade.get(value_key) or 0.0))
    block_values = list(blocks.values())
    if not block_values:
        return 0.0, 0.0
    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(max(1, resamples)):
        sampled: list[float] = []
        for _ in range(len(block_values)):
            sampled.extend(block_values[rng.randrange(len(block_values))])
        if sampled:
            means.append(sum(sampled) / len(sampled))
        else:
            means.append(0.0)
    means.sort()
    alpha = (1.0 - confidence) / 2.0
    return round(percentile(means, alpha), 4), round(percentile(means, 1.0 - alpha), 4)
