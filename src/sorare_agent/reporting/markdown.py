"""Markdown report generator for daily/weekly trading reviews and Gameweek summaries."""

from __future__ import annotations

from typing import Any

from sorare_agent.config import AgentConfig
from sorare_agent.gameplay.submitter import format_preset_fallback_markdown
from sorare_agent.models import OptimizedLineup, SquadGapRecommendation, utc_now


def render_performance_report(
    period: str,
    config: AgentConfig,
    summary: dict[str, Any],
    inventory: dict[str, Any],
    lineups: list[OptimizedLineup] | None = None,
    upgrades: list[SquadGapRecommendation] | None = None,
) -> str:
    now_str = utc_now().strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"# Sorare Agent {period.title()} Report ({now_str})",
        "",
        f"- **Mode**: `{config.mode.value}` | **Sport**: `{config.sport}` | **Rarity**: `{config.rarity}`",
        f"- **Budget Cap**: `€{config.max_budget_eur:.2f}` | **Max Trade**: `€{config.max_trade_eur:.2f}` | **Daily Loss Stop**: `€{config.max_daily_loss_eur:.2f}`",
        f"- **Kill Switch**: `{'ACTIVE' if config.is_kill_switch_active else 'OFF'}`",
        "",
        "## 1. Paper / Trading Performance",
        "",
        "| Metric | Value |",
        "| :--- | ---: |",
        f"| Closed Trades | {summary.get('closed_trades', 0)} |",
        f"| Open Positions | {summary.get('open_positions', 0)} |",
        f"| Win Rate | {summary.get('win_rate', 0.0) * 100:.1f}% |",
        f"| Realized P&L | €{summary.get('realized_pnl_eur', 0.0):+.2f} |",
        f"| Unrealized P&L | €{summary.get('unrealized_pnl_eur', 0.0):+.2f} |",
        f"| Total P&L | €{summary.get('total_pnl_eur', 0.0):+.2f} |",
        f"| Max Drawdown | €{summary.get('max_drawdown_eur', 0.0):.2f} |",
        f"| Profit Factor | {summary.get('profit_factor', 0.0):.2f} |",
        f"| Deployed Capital | €{summary.get('deployed_eur', 0.0):.2f} |",
        "",
        "## 2. Inventory & Risk Alerts",
        "",
        f"- Open exposure: **€{inventory.get('total_exposure_eur', 0.0):.2f}** across **{inventory.get('open_count', 0)}** cards.",
    ]

    alerts = inventory.get("alerts") or []
    if alerts:
        lines.append("")
        for alert in alerts:
            lines.append(f"- **[{alert['severity'].upper()}]** `{alert['type']}`: {alert.get('message') or alert}")
    else:
        lines.append("- No concentration, aging, or stop-loss alerts.")

    if lineups is not None:
        lines.extend(["", "## 3. Upcoming Gameweek Lineups", "", format_preset_fallback_markdown(lineups)])

    if upgrades:
        lines.extend(
            [
                "",
                "## 4. Top '+1 Card' Squad Upgrade Targets (Within €20 Cap)",
                "",
                "| Competition | Candidate | Pos | Price | Score Gain | Gain/€ | Replaces |",
                "| :--- | :--- | :---: | ---: | ---: | ---: | :--- |",
            ]
        )
        for u in upgrades:
            lines.append(
                f"| `{u.leaderboard_slug}` | `{u.candidate_player_slug}` | {u.candidate_position.value} | "
                f"€{u.ask_price_eur:.2f} | +{u.score_gain:.1f} | {u.score_gain_per_eur:.2f} | "
                f"`{u.replaced_card_slug or 'fills empty'}` |"
            )

    lines.append("")
    return "\n".join(lines)
