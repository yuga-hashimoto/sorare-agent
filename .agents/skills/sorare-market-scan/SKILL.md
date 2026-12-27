---
name: sorare-market-scan
description: >-
  Use this skill when scanning the Sorare Football Limited market for undervalued swing-trade
  candidates, combining deterministic expected-value filters with external news/injury/lineup context,
  and drafting structured TradeIntent JSON proposals.
---

# Sorare Market Scan & Catalyst Evaluation

Focus on **hours-to-weeks swing trades backed by liquidity and news catalysts**, never millisecond sniping.

## Steps

1. **Check system safety status first**:
   - Call `sorare-read` tool `get_system_status` (or run `.venv/bin/sorare-agent status`).
   - Confirm `kill_switch_active == false`, `circuit_breaker.tripped == 0`, and check remaining budget / daily caps.
2. **Pull market candidates and recent sales**:
   - Run `.venv/bin/sorare-agent scan` (or query `search_recent_sales` via `sorare-read`).
3. **Evaluate external context (AI/LLM layer)**:
   - Gather injury updates, transfer news, suspension returns, fixture runs, and manager quotes.
   - Convert findings into strict `NewsSignal` fields: `confidence` (0.0–1.0), `catalyst_type`, `horizon_days`, `price_impact_pct` (-0.50..+0.50), `score_impact_pts`, `summary`, `source_url`.
   - Store verified signals via `sorare-agent add-signal` or `sorare-exec.record_news_signal` (only if enabled).
4. **Run deterministic EV & liquidity filter**:
   - Call `sorare-read.evaluate_market_candidate` for each candidate.
   - Strictly reject any candidate with `passed == false` (fees, FX spread, thin 30-day sales, slow turnover, or falling-knife floor).
5. **Emit structured TradeIntent JSON only**:
   - Present passing candidates with ask price, fair value, net expected profit (€), ROI (%), liquidity, and catalyst summary.
   - In `MODE=paper`, record virtual buys via `PaperBroker`; in `MODE=approval`, stage pending approval and wait for explicit user confirmation.
