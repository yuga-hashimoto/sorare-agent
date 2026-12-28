"""Walk-forward backtest over stored secondary sales (strictly no look-ahead).

Every entered trade is closed by target, stop-loss, max-holding, or end-of-data;
forced exits are driven by the global clock so unsold trades never vanish.
"""

from __future__ import annotations

import random
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sorare_agent.config import AgentConfig
from sorare_agent.models import (
    MAKER_FILL_DEAL_TYPE,
    SECONDARY_DEAL_TYPE,
    Rarity,
    SaleRecord,
    utc_now,
)
from sorare_agent.storage.db import Database
from sorare_agent.trading.stats import clustered_bootstrap_ci, max_drawdown
from sorare_agent.trading.valuation import (
    recency_weighted_sales_median,
    sales_dispersion_ratio,
)

EXIT_REASONS = ("target", "stop_loss", "max_holding", "end_of_data")


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _key(sale: SaleRecord) -> tuple[str, str, bool]:
    return (sale.player_slug, sale.rarity.value, bool(sale.in_season))


def _falling(sales: Sequence[SaleRecord], ratio: float) -> bool:
    ordered = sorted(sales, key=lambda s: _aware(s.sold_at))
    if len(ordered) < 3:
        return False
    half = max(1, len(ordered) // 2)
    older = sorted(s.price_eur for s in ordered[:half])
    recent = sorted(s.price_eur for s in ordered[-half:])

    def _med(values: list[float]) -> float:
        mid = len(values) // 2
        return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2.0

    older_med = _med(older)
    recent_med = _med(recent)
    return older_med > 0 and recent_med < older_med * ratio


def _window_sales(
    history: dict[tuple[str, str, bool], list[SaleRecord]],
    key: tuple[str, str, bool],
    event_time: datetime,
    *,
    include_same_time: bool = False,
) -> list[SaleRecord]:
    cutoff = event_time - timedelta(days=30.0)
    prior = []
    for sale in history.get(key, []):
        when = _aware(sale.sold_at)
        if when < cutoff:
            continue
        if include_same_time:
            if when <= event_time:
                prior.append(sale)
        elif when < event_time:
            prior.append(sale)
    return prior


def _trailing_median(
    history: dict[tuple[str, str, bool], list[SaleRecord]],
    key: tuple[str, str, bool],
    event_time: datetime,
    config: AgentConfig,
) -> float | None:
    prior = _window_sales(history, key, event_time)
    if len(prior) < config.min_recent_sales_30d:
        return None
    if sales_dispersion_ratio(prior) > config.max_sales_dispersion_ratio:
        return None
    if _falling(prior, config.falling_trend_ratio):
        return None
    latest_age_days = (event_time - max(_aware(s.sold_at) for s in prior)).total_seconds() / 86400.0
    if latest_age_days > config.max_sale_age_days:
        return None
    median = recency_weighted_sales_median(
        prior, half_life_days=config.recency_half_life_days, now=event_time
    )
    return median if median > 0 else None


def _exit_median(
    history: dict[tuple[str, str, bool], list[SaleRecord]],
    key: tuple[str, str, bool],
    event_time: datetime,
    config: AgentConfig,
    fallback: float,
) -> float:
    prior = _window_sales(history, key, event_time, include_same_time=True)
    if not prior:
        return fallback
    median = recency_weighted_sales_median(
        prior, half_life_days=config.recency_half_life_days, now=event_time
    )
    return median if median > 0 else fallback


def _net_pnl(entry_price: float, exit_price: float, config: AgentConfig) -> float:
    fee_rate = config.market_fee_bps / 10_000.0
    fx_rate = config.fx_spread_bps / 10_000.0
    slip = config.base_slippage_pct
    proceeds = exit_price * (1.0 - fee_rate - slip)
    cost = entry_price * (1.0 + fx_rate)
    return round(proceeds - cost, 4)


def _target_exit(strategy: str, trailing: float, entry_price: float, config: AgentConfig) -> float:
    fee_rate = config.market_fee_bps / 10_000.0
    fx_rate = config.fx_spread_bps / 10_000.0
    margin = 0.01 if strategy == "taker" else 0.02
    return round(max(trailing, entry_price * (1.0 + fee_rate + fx_rate + margin)), 4)


def _trade_record(
    *,
    player_slug: str,
    entry_at: datetime,
    exit_at: datetime,
    entry_price: float,
    exit_price: float,
    pnl: float,
    strategy: str,
    queue: int,
    key: tuple[str, str, bool],
    exit_reason: str,
) -> dict[str, Any]:
    return {
        "player_slug": player_slug,
        "rarity": key[1],
        "in_season": key[2],
        "entry_at": _aware(entry_at).isoformat(),
        "exit_at": _aware(exit_at).isoformat(),
        "entry_price_eur": round(entry_price, 4),
        "exit_price_eur": round(exit_price, 4),
        "net_pnl_eur": pnl,
        "roi": round(pnl / entry_price, 4) if entry_price > 0 else 0.0,
        "strategy": strategy,
        "queue": queue,
        "exit_reason": exit_reason,
    }


def _deployed(open_trades: list[dict[str, Any]], open_bids: list[dict[str, Any]]) -> float:
    return round(
        sum(float(t["entry_price_eur"]) for t in open_trades)
        + sum(float(b["bid_price_eur"]) for b in open_bids),
        4,
    )


def _simulate(
    events: list[SaleRecord],
    config: AgentConfig,
    *,
    strategy: str,
    queue: int,
    capture_probability: float,
    seed: int,
    random_entries: bool = False,
) -> dict[str, Any]:
    rng = random.Random(seed)
    history: dict[tuple[str, str, bool], list[SaleRecord]] = {}
    open_trades: list[dict[str, Any]] = []
    open_bids: list[dict[str, Any]] = []
    closed: list[dict[str, Any]] = []
    max_deployed = 0.0
    skipped_late_entries = 0
    data_end = max((_aware(e.sold_at) for e in events), default=_aware(utc_now()))
    entry_cutoff = data_end - timedelta(days=config.max_holding_days)
    stop_drop = config.stop_loss_floor_drop_pct
    discount = config.exit_bid_discount

    def _close_trade(
        trade: dict[str, Any],
        *,
        exit_time: datetime,
        exit_price: float,
        reason: str,
    ) -> None:
        pnl = _net_pnl(float(trade["entry_price_eur"]), exit_price, config)
        closed.append(
            _trade_record(
                player_slug=str(trade["player_slug"]),
                entry_at=trade["entry_at"],
                exit_at=exit_time,
                entry_price=float(trade["entry_price_eur"]),
                exit_price=exit_price,
                pnl=pnl,
                strategy=strategy,
                queue=queue,
                key=trade["key"],
                exit_reason=reason,
            )
        )
        if trade in open_trades:
            open_trades.remove(trade)

    def _process_deadlines(now_time: datetime, *, include_equal: bool = False) -> None:
        due = []
        for trade in open_trades:
            deadline = _aware(trade["entry_at"]) + timedelta(days=config.max_holding_days)
            if deadline < data_end and (deadline < now_time or (include_equal and deadline == now_time)):
                due.append((deadline, trade))
        due.sort(key=lambda item: item[0])
        for deadline, trade in due:
            if trade not in open_trades:
                continue
            median = _exit_median(
                history, trade["key"], deadline, config, float(trade["last_median"])
            )
            trade["last_median"] = median
            price = round(median * (1.0 - discount), 4)
            _close_trade(trade, exit_time=deadline, exit_price=price, reason="max_holding")
            max_deployed_update()

    def max_deployed_update() -> None:
        nonlocal max_deployed
        max_deployed = max(max_deployed, _deployed(open_trades, open_bids))

    def _check_stops(event_key: tuple[str, str, bool], event_time: datetime, exclude: set[int]) -> None:
        candidates = [
            t
            for t in open_trades
            if t["key"] == event_key and id(t) not in exclude
        ]
        if not candidates:
            return
        median = _exit_median(history, event_key, event_time, config, 0.0)
        if median <= 0:
            return
        for trade in candidates:
            trade["last_median"] = median
            stop_level = float(trade["entry_price_eur"]) * (1.0 - stop_drop)
            if median <= stop_level + 1e-9:
                price = round(median * (1.0 - discount), 4)
                _close_trade(trade, exit_time=event_time, exit_price=price, reason="stop_loss")

    for event in events:
        event_time = _aware(event.sold_at)
        event_key = _key(event)

        # Global clock: max-holding deadlines before this event.
        _process_deadlines(event_time, include_equal=True)
        # Maker bids expire only after the event time, so fills dated <= expires_at can still fill.
        open_bids = [b for b in open_bids if _aware(b["expires_at"]) >= event_time]
        max_deployed_update()

        sale_used_for_exit = False
        if event.deal_type == SECONDARY_DEAL_TYPE:
            matching = [
                t
                for t in open_trades
                if t["key"] == event_key and event.price_eur + 1e-9 >= float(t["target_exit_eur"])
            ]
            for trade in matching:
                trade["qual_count"] += 1
            ready = [t for t in matching if int(t["qual_count"]) >= queue]
            if ready:
                ready.sort(key=lambda t: t["entry_at"])
                trade = ready[0]
                exit_price = float(trade["target_exit_eur"])
                _close_trade(trade, exit_time=event_time, exit_price=exit_price, reason="target")
                sale_used_for_exit = True

        if event.deal_type == MAKER_FILL_DEAL_TYPE and strategy == "maker" and random_entries:
            trailing = _trailing_median(history, event_key, event_time, config)
            if trailing is not None:
                can_open = (
                    event.price_eur <= config.max_trade_eur
                    and all(t["key"] != event_key for t in open_trades)
                    and _deployed(open_trades, open_bids) + event.price_eur <= config.max_budget_eur + 1e-9
                )
                if can_open:
                    if event_time > entry_cutoff:
                        skipped_late_entries += 1
                    elif rng.random() < capture_probability:
                        open_trades.append(
                            {
                                "key": event_key,
                                "player_slug": event.player_slug,
                                "entry_at": event_time,
                                "entry_price_eur": event.price_eur,
                                "target_exit_eur": _target_exit(
                                    "maker", trailing, event.price_eur, config
                                ),
                                "qual_count": 0,
                                "last_median": trailing,
                            }
                        )
        elif event.deal_type == MAKER_FILL_DEAL_TYPE and strategy == "maker":
            candidates = [
                b
                for b in open_bids
                if b["key"] == event_key
                and event.price_eur <= float(b["bid_price_eur"]) + 1e-9
                and _aware(b["created_at"]) < event_time <= _aware(b["expires_at"])
                and all(t["key"] != event_key for t in open_trades)
            ]
            if candidates:
                candidates.sort(key=lambda b: b["created_at"])
                bid = candidates[0]
                if event_time > entry_cutoff:
                    open_bids.remove(bid)
                    skipped_late_entries += 1
                elif rng.random() < capture_probability:
                    open_bids.remove(bid)
                    open_trades.append(
                        {
                            "key": event_key,
                            "player_slug": event.player_slug,
                            "entry_at": event_time,
                            "entry_price_eur": float(bid["bid_price_eur"]),
                            "target_exit_eur": float(bid["target_exit_eur"]),
                            "qual_count": 0,
                            "last_median": float(bid.get("last_median", event.price_eur)),
                        }
                    )

        trailing_for_entry = _trailing_median(history, event_key, event_time, config)
        if event.deal_type == SECONDARY_DEAL_TYPE:
            history.setdefault(event_key, []).append(event)

        # Stop-loss on trading history after this observed sale (excluding entries at this same event).
        _check_stops(event_key, event_time, exclude=set())

        if event.deal_type == SECONDARY_DEAL_TYPE and trailing_for_entry is not None:
            if strategy == "taker":
                has_activity = any(t["key"] == event_key for t in open_trades) or any(
                    b["key"] == event_key for b in open_bids
                )
                price_ok = random_entries or (
                    event.price_eur <= trailing_for_entry * config.taker_entry_ratio_to_median + 1e-9
                )
                if (
                    not sale_used_for_exit
                    and price_ok
                    and event.price_eur <= config.max_trade_eur
                    and not has_activity
                    and _deployed(open_trades, open_bids) + event.price_eur <= config.max_budget_eur + 1e-9
                ):
                    if event_time > entry_cutoff:
                        skipped_late_entries += 1
                    elif rng.random() < capture_probability:
                        open_trades.append(
                            {
                                "key": event_key,
                                "player_slug": event.player_slug,
                                "entry_at": event_time,
                                "entry_price_eur": event.price_eur,
                                "target_exit_eur": _target_exit(
                                    "taker", trailing_for_entry, event.price_eur, config
                                ),
                                "qual_count": 0,
                                "last_median": trailing_for_entry,
                            }
                        )
            elif strategy == "maker" and not random_entries:
                has_activity = any(t["key"] == event_key for t in open_trades) or any(
                    b["key"] == event_key for b in open_bids
                )
                bid_price = round(trailing_for_entry * config.maker_bid_ratio_to_median, 4)
                if (
                    not has_activity
                    and bid_price > 0
                    and bid_price <= config.max_trade_eur
                    and _deployed(open_trades, open_bids) + bid_price <= config.max_budget_eur + 1e-9
                ):
                    if event_time > entry_cutoff:
                        skipped_late_entries += 1
                    else:
                        open_bids.append(
                            {
                                "key": event_key,
                                "player_slug": event.player_slug,
                                "bid_price_eur": bid_price,
                                "target_exit_eur": _target_exit(
                                    "maker", trailing_for_entry, bid_price, config
                                ),
                                "created_at": event_time,
                                "expires_at": event_time + timedelta(hours=config.maker_bid_ttl_hours),
                                "last_median": trailing_for_entry,
                            }
                        )
        max_deployed_update()

    # Force all remaining open positions closed at end of data.
    for trade in sorted(list(open_trades), key=lambda t: t["entry_at"]):
        if trade not in open_trades:
            continue
        median = _exit_median(
            history, trade["key"], data_end, config, float(trade["last_median"])
        )
        price = round(median * (1.0 - discount), 4)
        _close_trade(trade, exit_time=data_end, exit_price=price, reason="end_of_data")

    return {
        "trades": closed,
        "max_deployed_eur": round(max_deployed, 4),
        "skipped_late_entries": skipped_late_entries,
    }


def _metrics(
    simulation: dict[str, Any],
    config: AgentConfig,
    *,
    resamples: int,
    seed: int,
    strategy: str,
) -> dict[str, Any]:
    trades: list[dict[str, Any]] = list(simulation["trades"])
    ordered = sorted(trades, key=lambda t: str(t["exit_at"]))
    pnls = [float(t["net_pnl_eur"]) for t in ordered]
    total_pnl = round(sum(pnls), 4)
    total_cost = sum(float(t["entry_price_eur"]) for t in ordered)
    wins = [p for p in pnls if p > 0]
    mean_profit = round(total_pnl / len(pnls), 4) if pnls else 0.0
    ci_low, ci_high = clustered_bootstrap_ci(
        ordered,
        value_key="net_pnl_eur",
        resamples=resamples,
        seed=seed,
    )
    exit_reasons = {reason: 0 for reason in EXIT_REASONS}
    for trade in ordered:
        reason = str(trade.get("exit_reason") or "end_of_data")
        exit_reasons[reason] = exit_reasons.get(reason, 0) + 1
    by_half = _by_half(ordered, resamples=resamples, seed=seed)
    by_player: dict[str, dict[str, Any]] = {}
    for player in sorted({str(t["player_slug"]) for t in ordered}):
        subset = [t for t in ordered if str(t["player_slug"]) == player]
        subset_pnls = [float(t["net_pnl_eur"]) for t in subset]
        player_cost = sum(float(t["entry_price_eur"]) for t in subset)
        by_player[player] = {
            "trades": len(subset),
            "net_pnl_eur": round(sum(subset_pnls), 4),
            "mean_profit_eur": round(sum(subset_pnls) / len(subset_pnls), 4),
            "roi": round(sum(subset_pnls) / player_cost, 4) if player_cost > 0 else 0.0,
            "win_rate": round(len([p for p in subset_pnls if p > 0]) / len(subset_pnls), 4),
        }
    return {
        "strategy": strategy,
        "trades": len(ordered),
        "entries": len(ordered),
        "exit_reasons": exit_reasons,
        "skipped_late_entries": int(simulation["skipped_late_entries"]),
        "net_pnl_eur": total_pnl,
        "mean_profit_eur": mean_profit,
        "roi": round(total_pnl / total_cost, 4) if total_cost > 0 else 0.0,
        "win_rate": round(len(wins) / len(pnls), 4) if pnls else 0.0,
        "max_drawdown_eur": max_drawdown(pnls),
        "bootstrap_ci_95": [ci_low, ci_high],
        "bootstrap_ci_lower_eur": ci_low,
        "max_deployed_eur": simulation["max_deployed_eur"],
        "distinct_players": len(by_player),
        "by_half": by_half,
        "by_player": by_player,
        "trades_detail": ordered,
    }


def _by_half(
    trades: list[dict[str, Any]],
    *,
    resamples: int,
    seed: int,
) -> dict[str, dict[str, Any]]:
    def _empty() -> dict[str, Any]:
        return {
            "trades": 0,
            "net_pnl_eur": 0.0,
            "mean_profit_eur": 0.0,
            "roi": 0.0,
            "win_rate": 0.0,
            "max_drawdown_eur": 0.0,
            "bootstrap_ci_95": [0.0, 0.0],
        }

    if not trades:
        return {"first": _empty(), "second": _empty()}
    entry_times = [datetime.fromisoformat(str(t["entry_at"])) for t in trades]
    start = min(entry_times)
    end = max(entry_times)
    midpoint = start + (end - start) / 2

    def _summarize(subset: list[dict[str, Any]]) -> dict[str, Any]:
        if not subset:
            return _empty()
        pnls = [float(t["net_pnl_eur"]) for t in subset]
        total = round(sum(pnls), 4)
        cost = sum(float(t["entry_price_eur"]) for t in subset)
        ci_low, ci_high = clustered_bootstrap_ci(subset, resamples=resamples, seed=seed)
        return {
            "trades": len(subset),
            "net_pnl_eur": total,
            "mean_profit_eur": round(total / len(subset), 4),
            "roi": round(total / cost, 4) if cost > 0 else 0.0,
            "win_rate": round(len([p for p in pnls if p > 0]) / len(subset), 4),
            "max_drawdown_eur": max_drawdown(pnls),
            "bootstrap_ci_95": [ci_low, ci_high],
        }

    first = [t for t in trades if datetime.fromisoformat(str(t["entry_at"])) <= midpoint]
    second = [t for t in trades if datetime.fromisoformat(str(t["entry_at"])) > midpoint]
    return {"first": _summarize(first), "second": _summarize(second)}


def run_backtest(
    db: Database,
    config: AgentConfig,
    *,
    strategy: str = "taker",
    queues: Sequence[int] = (1, 3),
    capture_probability: float | None = None,
    seed: int | None = None,
    bootstrap_resamples: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Walk-forward backtest over stored secondary sales for one strategy."""
    norm_strategy = strategy.strip().lower()
    if norm_strategy not in ("taker", "maker"):
        raise ValueError("strategy must be 'taker' or 'maker'")
    cap = config.backtest_capture_probability if capture_probability is None else float(capture_probability)
    seed_val = config.backtest_seed if seed is None else int(seed)
    resamples = (
        config.backtest_bootstrap_resamples
        if bootstrap_resamples is None
        else max(1, int(bootstrap_resamples))
    )
    rarity = Rarity(config.rarity)
    deal_types = [SECONDARY_DEAL_TYPE]
    if norm_strategy == "maker":
        deal_types.append(MAKER_FILL_DEAL_TYPE)
    raw_sales = db.get_sales_for_fill(
        deal_types=tuple(deal_types),
        until=_aware(now or utc_now()),
    )
    events = [
        s
        for s in raw_sales
        if s.rarity == rarity and s.in_season is not None and s.deal_type in deal_types
    ]
    events.sort(key=lambda s: (_aware(s.sold_at), s.sale_id))

    queue_results: dict[str, dict[str, Any]] = {}
    for queue in queues:
        simulation = _simulate(
            events,
            config,
            strategy=norm_strategy,
            queue=int(queue),
            capture_probability=cap,
            seed=seed_val,
        )
        queue_results[str(queue)] = _metrics(
            simulation,
            config,
            resamples=resamples,
            seed=seed_val,
            strategy=norm_strategy,
        )

    baseline_sim = _simulate(
        events,
        config,
        strategy=norm_strategy,
        queue=3 if "3" in {str(q) for q in queues} else int(queues[-1]) if queues else 1,
        capture_probability=cap,
        seed=seed_val + 1000,
        random_entries=True,
    )
    for trade in baseline_sim["trades"]:
        trade["strategy"] = "buy_at_random"
    baseline = _metrics(
        baseline_sim,
        config,
        resamples=resamples,
        seed=seed_val + 1000,
        strategy="buy_at_random",
    )

    verdict_reasons: list[str] = []
    q3 = queue_results.get("3")
    if q3 is None:
        verdict_reasons.append("queue=3 result is required for verdict")
    else:
        ci_low = float(q3["bootstrap_ci_95"][0])
        if ci_low <= 0:
            verdict_reasons.append(
                f"queue=3 bootstrap 95% CI lower bound €{ci_low:.4f} is not > 0"
            )
        if int(q3["trades"]) < config.backtest_min_queue3_trades:
            verdict_reasons.append(
                f"queue=3 trades {q3['trades']} < required {config.backtest_min_queue3_trades}"
            )
        if int(q3["distinct_players"]) < config.backtest_min_distinct_players:
            verdict_reasons.append(
                f"distinct players {q3['distinct_players']} < required "
                f"{config.backtest_min_distinct_players}"
            )
        for half in ("first", "second"):
            half_trades = int(q3["by_half"][half]["trades"])
            if half_trades < config.backtest_min_half_trades:
                verdict_reasons.append(
                    f"{half} half trades {half_trades} < required {config.backtest_min_half_trades}"
                )
            if float(q3["by_half"][half]["mean_profit_eur"]) <= 0:
                verdict_reasons.append(f"{half} time half mean profit is not positive")
    verdict = "EDGE" if not verdict_reasons else "NO EDGE"
    if verdict == "NO EDGE":
        verdict_reasons.append(
            "NO EDGE: evidence does not support trading this strategy with real funds"
        )

    limitations = [
        (
            "Historical listings are unavailable; entries are proxied by observed secondary sales "
            "(SINGLE_SALE_OFFER for taker, later SINGLE_BUY_OFFER for maker fills)."
        ),
        (
            f"Entry/fill capture uses a fixed-seed Bernoulli probability ({cap:.0%}, seed {seed_val}); "
            "real fill probability is unknown and cannot be observed from completed trades alone."
        ),
        (
            f"Portfolio simulation enforces the €{config.max_budget_eur:.2f} budget with overlapping positions "
            f"and a €{config.max_trade_eur:.2f} per-trade cap."
        ),
        (
            "Every entered trade is closed by target, stop-loss, max-holding, or end-of-data at conservative "
            "prices; entries in the last max_holding_days of data are skipped to avoid truncated outcomes."
        ),
        "Bootstrap 95% CI of mean profit per trade resamples player-week blocks, not single trades.",
        "Profit is not guaranteed; past simulated results may not repeat.",
    ]
    top_queue_key = "3" if "3" in queue_results else str(queues[-1]) if queues else "1"
    top_trades = queue_results.get(top_queue_key, {}).get("trades_detail", [])
    return {
        "strategy": norm_strategy,
        "queues": queue_results,
        "verdict": verdict,
        "verdict_reasons": verdict_reasons,
        "baseline_buy_at_random": baseline,
        "trades": top_trades,
        "skipped_late_entries": queue_results.get(top_queue_key, {}).get("skipped_late_entries", 0),
        "limitations": limitations,
        "capture_probability": cap,
        "seed": seed_val,
        "generated_at": utc_now().isoformat(),
    }


def render_backtest_markdown(report: dict[str, Any]) -> str:
    """Render a backtest result (single strategy or CLI multi-strategy wrapper) as Markdown."""
    reports: dict[str, dict[str, Any]]
    if "reports" in report and isinstance(report["reports"], dict):
        reports = {str(k): v for k, v in report["reports"].items()}
    else:
        reports = {str(report.get("strategy", "strategy")): report}

    lines = [
        "# Sorare Agent Walk-Forward Backtest",
        "",
        "Profit is not guaranteed. Simulated results are hypotheses, not promises.",
        "",
    ]
    for name, rep in reports.items():
        lines.extend(
            [
                f"## Strategy: `{name}` — Verdict: **{rep.get('verdict', 'NO EDGE')}**",
                "",
                (
                    f"- Capture probability: `{rep.get('capture_probability', 0):.0%}` "
                    f"(seed `{rep.get('seed', 0)}`)"
                ),
                f"- Skipped late entries: `{rep.get('skipped_late_entries', 0)}`",
                "",
            ]
        )
        if rep.get("verdict_reasons"):
            lines.append("### Verdict reasons")
            lines.extend(f"- {reason}" for reason in rep["verdict_reasons"])
            lines.append("")
        for queue_key, metrics in (rep.get("queues") or {}).items():
            reasons = metrics.get("exit_reasons") or {}
            lines.extend(
                [
                    f"### Queue = {queue_key}",
                    "",
                    "| Metric | Value |",
                    "| :--- | ---: |",
                    f"| Trades | {metrics['trades']} |",
                    f"| Net PnL after fees | €{metrics['net_pnl_eur']:+.2f} |",
                    f"| ROI | {metrics['roi'] * 100:.1f}% |",
                    f"| Win rate | {metrics['win_rate'] * 100:.1f}% |",
                    f"| Mean profit / trade | €{metrics['mean_profit_eur']:+.2f} |",
                    f"| Max drawdown | €{metrics['max_drawdown_eur']:.2f} |",
                    f"| Max deployed | €{metrics['max_deployed_eur']:.2f} |",
                    (
                        f"| Bootstrap 95% CI (mean) | €{metrics['bootstrap_ci_95'][0]:+.2f} to "
                        f"€{metrics['bootstrap_ci_95'][1]:+.2f} |"
                    ),
                    f"| Exit reasons | target {reasons.get('target', 0)}, stop_loss "
                    f"{reasons.get('stop_loss', 0)}, max_holding {reasons.get('max_holding', 0)}, "
                    f"end_of_data {reasons.get('end_of_data', 0)} |",
                    "",
                    "#### By time half",
                    "",
                    "| Half | Trades | Net PnL | ROI | Win rate |",
                    "| :--- | ---: | ---: | ---: | ---: |",
                ]
            )
            for half in ("first", "second"):
                h = metrics["by_half"][half]
                lines.append(
                    f"| {half} | {h['trades']} | €{h['net_pnl_eur']:+.2f} | "
                    f"{h['roi'] * 100:.1f}% | {h['win_rate'] * 100:.1f}% |"
                )
            lines.extend(
                [
                    "",
                    "#### By player",
                    "",
                    "| Player | Trades | Net PnL | ROI | Win rate |",
                    "| :--- | ---: | ---: | ---: | ---: |",
                ]
            )
            for player, stats in metrics["by_player"].items():
                lines.append(
                    f"| `{player}` | {stats['trades']} | €{stats['net_pnl_eur']:+.2f} | "
                    f"{stats['roi'] * 100:.1f}% | {stats['win_rate'] * 100:.1f}% |"
                )
            lines.append("")
        base = rep.get("baseline_buy_at_random") or {}
        if base:
            lines.extend(
                [
                    "### Buy-at-random baseline",
                    "",
                    (
                        f"- Trades: {base.get('trades', 0)} | Net PnL: €{base.get('net_pnl_eur', 0):+.2f} | "
                        f"ROI: {base.get('roi', 0) * 100:.1f}% | Exit reasons: "
                        f"{base.get('exit_reasons', {})}"
                    ),
                    "",
                ]
            )
        lines.extend(["### Limitations", ""])
        lines.extend(f"- {lim}" for lim in rep.get("limitations", []))
        lines.append("")
    return "\n".join(lines)
