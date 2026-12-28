"""GO / NO-GO readiness gate per strategy, backed by current paper marks and fresh backtests."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sorare_agent.config import AgentConfig
from sorare_agent.storage.db import Database
from sorare_agent.trading.backtest import run_backtest
from sorare_agent.trading.stats import clustered_bootstrap_ci, max_drawdown

READINESS_STRATEGIES = ("taker", "maker")


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return _aware(datetime.fromisoformat(str(value)))
    except ValueError:
        return None


def _strategy_trades(
    db: Database, config: AgentConfig, strategy: str, now: datetime
) -> tuple[list[dict[str, Any]], int, int]:
    closed = db.get_closed_positions("paper")
    trades: list[dict[str, Any]] = []
    closed_count = 0
    for row in closed:
        row_strategy = str(row.get("strategy") or "taker")
        if row_strategy != strategy:
            continue
        closed_count += 1
        trades.append(
            {
                "position_id": row.get("position_id"),
                "player_slug": row.get("player_slug") or "unknown",
                "entry_at": row.get("opened_at"),
                "closed_at": row.get("closed_at"),
                "net_pnl_eur": float(row.get("realized_pnl_eur") or 0.0),
                "entry_price_eur": float(row.get("entry_price_eur") or 0.0),
                "is_open": False,
            }
        )
    open_marked = 0
    for row in db.get_open_positions("paper"):
        row_strategy = str(row.get("strategy") or "taker")
        if row_strategy != strategy:
            continue
        open_marked += 1
        floor = float(row.get("current_floor_eur") or 0.0)
        mark_exit = round(floor * (1.0 - config.exit_bid_discount), 4)
        mark_fee = round(mark_exit * (config.market_fee_bps / 10_000.0), 4)
        entry_cost = float(row.get("entry_price_eur") or 0.0) + float(row.get("entry_fee_eur") or 0.0)
        marked_pnl = round((mark_exit - mark_fee) - entry_cost, 4)
        trades.append(
            {
                "position_id": row.get("position_id"),
                "player_slug": row.get("player_slug") or "unknown",
                "entry_at": row.get("opened_at"),
                "closed_at": now.isoformat(),
                "net_pnl_eur": marked_pnl,
                "entry_price_eur": float(row.get("entry_price_eur") or 0.0),
                "is_open": True,
            }
        )
    trades.sort(key=lambda t: str(t.get("closed_at") or ""))
    return trades, closed_count, open_marked


def _evaluate_strategy(
    db: Database,
    config: AgentConfig,
    strategy: str,
    *,
    ref: datetime,
    resamples: int,
    unknown_orders: list[dict[str, Any]],
    backtest_report: dict[str, Any] | None,
) -> dict[str, Any]:
    reasons: list[str] = []
    if unknown_orders:
        reasons.append(
            "Unresolved 'unknown' orders require manual reconciliation: "
            + ", ".join(str(o["order_id"]) for o in unknown_orders)
        )
    trades, closed_count, open_marked = _strategy_trades(db, config, strategy, ref)
    closed_trades = [t for t in trades if not t["is_open"]]
    if closed_count < config.readiness_min_closed_trades:
        reasons.append(
            f"Closed paper trades {closed_count} < required {config.readiness_min_closed_trades}"
        )
    span_days = 0.0
    if closed_trades:
        opened_times = [
            dt for dt in (_parse_iso(t.get("entry_at")) for t in closed_trades) if dt is not None
        ]
        closed_times = [
            dt for dt in (_parse_iso(t.get("closed_at")) for t in closed_trades) if dt is not None
        ]
        if opened_times and closed_times:
            span_days = max(0.0, (max(closed_times) - min(opened_times)).total_seconds() / 86400.0)
    if span_days < config.readiness_min_days:
        reasons.append(
            f"Paper trading span {span_days:.1f}d < required {config.readiness_min_days:.0f}d"
        )
    if trades:
        ci_low, ci_high = clustered_bootstrap_ci(
            trades,
            value_key="net_pnl_eur",
            time_key="entry_at",
            resamples=resamples,
            seed=config.backtest_seed,
        )
        pnls = [float(t["net_pnl_eur"]) for t in trades]
        drawdown = max_drawdown(pnls)
    else:
        ci_low, ci_high = 0.0, 0.0
        drawdown = 0.0
    if ci_low <= 0:
        reasons.append(f"Bootstrap 95% CI lower bound €{ci_low:.4f} is not > 0")
    if drawdown > config.readiness_max_drawdown_eur:
        reasons.append(
            f"Max drawdown €{drawdown:.2f} > limit €{config.readiness_max_drawdown_eur:.2f}"
        )
    if backtest_report is not None:
        report = backtest_report
    else:
        report = run_backtest(
            db,
            config,
            strategy=strategy,
            queues=(1, 3),
            bootstrap_resamples=resamples,
            seed=config.backtest_seed,
        )
    backtest_verdict = str(report.get("verdict", "NO EDGE"))
    if backtest_verdict != "EDGE":
        reasons.append(
            f"Backtest verdict is {backtest_verdict} (requires EDGE with queue=3 CI lower > 0, "
            f"at least {config.backtest_min_queue3_trades} trades across "
            f"{config.backtest_min_distinct_players} players, and >= "
            f"{config.backtest_min_half_trades} trades per half)"
        )
    return {
        "strategy": strategy,
        "status": "GO" if not reasons else "NO-GO",
        "reasons": reasons,
        "closed_paper_trades": closed_count,
        "open_positions_marked": open_marked,
        "paper_span_days": round(span_days, 2),
        "bootstrap_ci_95": [ci_low, ci_high],
        "bootstrap_ci_lower_eur": ci_low,
        "max_drawdown_eur": round(drawdown, 4),
        "backtest_verdict": backtest_verdict,
        "unknown_orders": [str(o["order_id"]) for o in unknown_orders],
    }


def evaluate_readiness(
    db: Database,
    config: AgentConfig,
    *,
    backtest_reports: dict[str, dict[str, Any]] | None = None,
    now: datetime | None = None,
    strategies: Sequence[str] | None = None,
) -> dict[str, Any]:
    ref = _aware(now or datetime.now(UTC))
    selected = tuple(strategies) if strategies is not None else READINESS_STRATEGIES
    unknown_orders = [
        o for o in db.get_unresolved_orders() if str(o.get("status")) == "unknown"
    ]
    resamples = max(50, min(int(config.backtest_bootstrap_resamples), 500))
    strategies_out: dict[str, dict[str, Any]] = {}
    all_reasons: list[str] = []
    for strategy in selected:
        report = None
        if backtest_reports and strategy in backtest_reports:
            report = backtest_reports[strategy]
        strategies_out[strategy] = _evaluate_strategy(
            db,
            config,
            strategy,
            ref=ref,
            resamples=resamples,
            unknown_orders=unknown_orders,
            backtest_report=report,
        )
        if strategies_out[strategy]["reasons"]:
            all_reasons.extend(
                f"{strategy}: {reason}" for reason in strategies_out[strategy]["reasons"]
            )
    any_go = any(s["status"] == "GO" for s in strategies_out.values())
    return {
        "status": "GO" if any_go else "NO-GO",
        "reasons": [] if any_go else all_reasons,
        "strategies": strategies_out,
        "unknown_orders": [str(o["order_id"]) for o in unknown_orders],
        "generated_at": ref.isoformat(),
        "disclaimer": "Profit is not guaranteed; paper results and backtests may not repeat.",
    }


def strategy_readiness_status(
    db: Database,
    config: AgentConfig,
    strategy: str,
) -> tuple[bool, list[str]]:
    result = evaluate_readiness(db, config, strategies=(strategy,))
    entry = result["strategies"].get(strategy)
    if entry is None:
        return False, [f"Unknown strategy '{strategy}'"]
    return bool(entry["status"] == "GO"), list(entry["reasons"])
