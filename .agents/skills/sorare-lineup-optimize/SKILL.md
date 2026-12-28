---
name: sorare-lineup-optimize
description: >-
  Use this skill when diagnosing Football squad weaknesses for an upcoming Sorare Gameweek,
  building duplicate-free optimal 5-card So5 lineups across competitions, or finding the best
  single card purchase within budget to raise expected rewards.
---

# Sorare Gameweek Lineup Optimization & Squad Gap Diagnosis

## Steps

1. **Sync squad & injury/news context**:
   - Inspect owned Limited cards via `sorare-read.optimize_owned_lineups` or `.venv/bin/sorare-agent lineup`.
   - Check active `NewsSignal` entries (`get_player_news_signals`) for injury, rotation, or suspension risks.
2. **Solve joint multi-competition lineups**:
   - Run the deterministic MILP optimizer (`src/sorare_agent/gameplay/optimizer.py`), verifying:
     - Zero card reuse across competitions.
     - Valid 5-slot composition (`Goalkeeper`, `Defender`, `Midfielder`, `Forward`, `EXTRA` outfield).
     - Exact compliance with rarity, U23 age, league, in-season count, same-club, and L15 score cap rules.
3. **Run "+1 card" squad gap analysis**:
   - Identify bottleneck slots (missing GK, injured starter, weak low-L15 slot) and rank market listings within `SORARE_MAX_TRADE_EUR` (€20) by marginal score gain and gain per EUR.
   - Cross-check top upgrade targets through `sorare-market-scan` so gameplay purchases also have resale liquidity.
4. **Lineup submission or Pre-Set fallback**:
   - In `MODE=paper`: never call live submit mutations; generate a copy-friendly Markdown report (`format_preset_fallback_markdown`) for manual / Pre-Set Lineups entry before the GW cutoff.
   - In `MODE=approval` / `MODE=auto`: only submit through `LineupSubmitter` after guardrails and human approval checks pass. Lineup submission mutations were **not tested against the real server as of 2026-12-28**; verify with a human-approved draft first. Profit is not guaranteed.
