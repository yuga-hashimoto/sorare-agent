---
name: sorare-trade-review
description: >-
  Use this skill when reviewing weekly paper-trading or live-trading performance,
  analyzing win rate, realized/unrealized P&L, maximum drawdown, inventory aging,
  backtest verdicts, and the per-strategy GO/NO-GO readiness gate.
---

# Sorare Trade & Paper-Trading Performance Review

Profit is not guaranteed. The purpose of this review is to decide honestly whether an edge exists, not to justify trading.

## Steps

1. **Collect performance, inventory, backtest, and readiness**:
   - Call `sorare-read.get_paper_performance` and `sorare-read.get_inventory_audit`, or run `.venv/bin/sorare-agent report weekly`.
   - Run `.venv/bin/sorare-agent backtest --strategy both` to produce JSON + Markdown walk-forward results from stored `SINGLE_SALE_OFFER` evidence (queue=1 and queue=3, per time half and per player, player-week-block bootstrap 95% CI, EUR100 budget with overlapping positions, same rule/target buy-at-random baseline, and explicit historical-listing/capture-probability limitations). Every entry must be closed by target/stop_loss/max_holding/end_of_data; late entries in the last `max_holding_days` are skipped and reported.
   - Run `.venv/bin/sorare-agent readiness` to get per-strategy GO / NO-GO with reasons.

2. **Analyze core risk & edge metrics**:
   - Realized P&L (€), Unrealized P&L (€), Win Rate (%), Profit Factor, Max Drawdown (€ and % of €100 budget).
   - Inspect closed trades: separate wins/losses by strategy (`taker` / `maker`), listing type, liquidity bucket, and holding days. Maker is paper-only.
   - Inspect open inventory alerts: aging cards near `max_holding_days`, floor drops near `stop_loss_floor_drop_pct`, discount-credit `sellable_after` locks (14 days), and club/league concentration.

3. **Audit guardrail triggers**:
   - Review `logs/audit.jsonl` and `agent_decisions` for blocked intents, mislisting blocks, circuit breaker trips, maker refusals in non-paper modes, or API rate-limit events.
   - Check for unresolved `unknown` orders — any unresolved unknown order forces NO-GO.

4. **Apply the readiness gate**:
   - A strategy is GO only with: at least 20 closed paper trades for that strategy over at least 14 days, bootstrap CI lower bound > 0, max drawdown ≤ €15 (open paper positions marked at floor × (1 − exit_bid_discount) minus fees are included in CI and drawdown), no unresolved `unknown` orders, and a backtest verdict recomputed from current sales of EDGE (queue=3 CI lower bound > 0, both time halves positive, ≥30 queue=3 trades, ≥5 distinct players, ≥10 trades per half; thresholds configurable). Stored EDGE results are never trusted for the gate.
   - `MODE=auto` live buys are blocked by `HardGuardrails` unless that strategy is GO.

5. **Produce the weekly report**:
   - Write actionable tuning proposals (e.g., tightening `min_recent_sales_30d`, adjusting `min_expected_roi` or exit bid discount).
   - Never recommend switching to `MODE=approval`/`MODE=auto` on the basis of paper or backtest results alone. Remember live signing, order submission, and lineup submission were untested against the real server as of 2026-12-28; verify them under human approval first.
   - Do not claim that profit is guaranteed or that an edge is proven.
