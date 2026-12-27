---
name: sorare-trade-review
description: >-
  Use this skill when reviewing weekly paper-trading or live-trading performance,
  analyzing win rate, realized/unrealized P&L, maximum drawdown, inventory aging,
  and proposing parameter or rule refinements.
---

# Sorare Trade & Paper-Trading Performance Review

## Steps

1. **Collect performance & inventory metrics**:
   - Call `sorare-read.get_paper_performance` and `sorare-read.get_inventory_audit` (or run `.venv/bin/sorare-agent report weekly`).
2. **Analyze core risk & edge metrics**:
   - Realized P&L (€), Unrealized P&L (€), Win Rate (%), Profit Factor, Max Drawdown (€ and % of €100 budget).
   - Inspect closed trades: separate wins/losses by catalyst type, listing type (`single_sale_offer` vs `auction`), liquidity bucket, and holding days.
   - Inspect open inventory alerts: aging cards near `max_holding_days`, floor drops near `stop_loss_floor_drop_pct`, and club/league concentration.
3. **Audit guardrail triggers**:
   - Review `logs/audit.jsonl` for blocked intents, mislisting blocks, circuit breaker trips, or API rate-limit events.
4. **Produce weekly Markdown report & go-live readiness check**:
   - Write actionable tuning proposals (e.g., tightening `min_recent_sales_30d`, adjusting `min_expected_roi` or exit bid discount).
   - Never recommend switching from `MODE=paper` to `MODE=approval`/`MODE=auto` until at least 20+ paper trades show positive net expectancy after fees/slippage and controlled drawdown.
