---
name: sorare-market-scan
description: >-
  Use this skill when scanning the Sorare Football Limited market for evidence-backed taker or
  maker candidates, combining deterministic secondary-sale evidence with external news context,
  and drafting structured TradeIntent JSON proposals.
---

# Sorare Market Scan (Evidence-Driven, Paper-First)

Trade only where secondary-market evidence supports it. Profit is not guaranteed; choosing not to trade is a valid result. Primary (`TokenPrimaryOffer`) prices are never an exit value.

## Steps

1. **Check system safety status first**:
   - Call `sorare-read` tool `get_system_status` (or run `.venv/bin/sorare-agent status`).
   - Confirm `kill_switch_active == false`, `circuit_breaker.tripped == 0`, and check remaining budget / daily caps.
   - Run `.venv/bin/sorare-agent readiness` before considering any real-money step. `MODE=auto` live buys are blocked by `HardGuardrails` unless the strategy's readiness is GO.

2. **Collect evidence with bounded requests**:
   - Run `.venv/bin/sorare-agent scan --limit 25` or `.venv/bin/sorare-agent run-cycle --limit 25 --dry-run`. In paper mode `run-cycle` defaults to both strategies (`--strategy both|taker|maker`) and first refreshes/settles active paper positions/listings/maker bids.
   - The scan reads newest-first via `last` and walks older pages with `before` (never `first`/`after`), sending `updatedAfter = max(persisted last_scan_at, now - scout_first_lookback_minutes)` (missing/unparseable `last_scan_at` means the lookback). When `limit` or `scan_max_pages` stops the scan it keeps the newest listings, sets `coverage_partial=True` only when older offers in the window were left unread, saves `last_scan_at` as the current run time on every successful run (partial or not), ignores/clears any stale `resume_cursor`/`resume_updated_after`, and never carries a backlog to the next cycle. It groups by `(player, season class)`, reuses fresh DB evidence within the fetch-time TTL, and respects the request budget (active paper keys have priority); duplicate listing ids across pages are counted and returned once.
   - `tokenPrices` always sends `from`; one request per `(player, season class)` because a root field may appear only once per query.

3. **Use only real secondary evidence**:
   - Exit evidence is `SINGLE_SALE_OFFER` only (`SINGLE_BUY_OFFER` is a seller accepting a lower bid, median around 0.75x normal sale price, and is never exit-value evidence).
   - Legacy plain `'TokenOffer'` rows are ambiguous and excluded until re-synced.
   - Floor evidence excludes the listing itself; the valuation uses the minimum of the recency-weighted same-season median and the best competing floor with a small undercut.
   - If the listing itself is the floor and no rival is known, a taker candidate that would otherwise pass fetches that player's live listings (bounded pages via `offer_page_size`) for the cheapest same-season Limited rival and re-evaluates; if no rival can be determined it is rejected.

4. **Evaluate external context (AI/LLM layer)**:
   - Gather injury updates, transfer news, suspension returns, fixture runs, and manager quotes.
   - Convert findings into strict `NewsSignal` fields: `confidence` (0.0–1.0), `catalyst_type`, `horizon_days`, `price_impact_pct` (-0.50..+0.50), `score_impact_pts`, `summary`, `source_url`.
   - News may modestly lower or raise value (clamped) but can never by itself turn a rejected listing into a buy.

5. **Choose a strategy behind the same interface**:
   - `taker`: buy an underpriced listing when net expected profit ≥ `SORARE_MIN_NET_PROFIT_EUR` (default 0.30) and ROI ≥ `SORARE_MIN_EXPECTED_ROI` (default 0.15) after live/config seller fee, FX buffer, and slippage.
   - `maker`: paper-only passive bid below the trailing sale median and resale by listing. No live mutation exists; approval/auto refuse it. A paper bid fills only when a later observed `SINGLE_BUY_OFFER` of the same player/season class is at or below the bid; it expires after `SORARE_MAKER_BID_TTL_HOURS` and reserves paper budget while open.
   - A maker trade cannot be relabelled as `taker` to bypass the paper-only gate: passive bids without an auction id are treated as maker intrinsically.
   - Reject thin sales, falling trends, wide dispersion, stale data, and mislisting-guard violations.

6. **Emit structured decisions only**:
   - Use `sorare-read.evaluate_market_candidate` / `sorare-agent run-cycle --dry-run` to review structured decisions and `trade_intents`.
   - In `MODE=paper`, virtual trades are recorded by `PaperBroker`; normal exits fill only on a later observed `SINGLE_SALE_OFFER` at/above the paper listing price. In `MODE=approval`, intents are staged as `pending_approval` and require an interactive human TTY `approve <ID>`.
   - Never promise profit or claim the edge is proven; backtest output states its proxy-sale and capture-probability limitations.
