"""Realistic MODE=paper trading simulator with slippage, fees, unfill risk, P&L, and drawdown."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any
from uuid import uuid4

from sorare_agent.config import AgentConfig, ExecutionMode
from sorare_agent.models import TradeAction, TradeIntent, utc_now
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.safety.guardrails import HardGuardrails
from sorare_agent.storage.db import Database


class PaperBroker:
    """Tracks virtual orders and positions against observed market floor/auction outcomes."""

    def __init__(
        self,
        config: AgentConfig,
        db: Database,
        guardrails: HardGuardrails,
        audit: AuditLogger,
    ) -> None:
        self.config = config
        self.db = db
        self.guardrails = guardrails
        self.audit = audit

    def submit_paper_buy(
        self,
        intent: TradeIntent,
        *,
        target_exit_eur: float | None = None,
        slippage_bps: int = 100,
        auction_won: bool = True,
    ) -> dict[str, Any]:
        """Record a virtual buy/bid after passing deterministic guardrails."""
        decision = self.guardrails.evaluate_trade(intent, is_live_send=False, actor="paper_broker")
        if not decision.allowed:
            self.db.save_trade_intent(intent, status="blocked", mode=ExecutionMode.PAPER.value)
            return {"executed": False, "status": "blocked", "reasons": decision.reasons}

        order_id = f"paper-ord-{uuid4().hex[:10]}"
        now = utc_now().isoformat()

        # Simulate realistic non-fill risk on auctions (e.g., outbid by another manager)
        if intent.action == TradeAction.BID_AUCTION and not auction_won:
            self.db.save_trade_intent(intent, status="unfilled_paper", mode=ExecutionMode.PAPER.value)
            with self.db.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO orders (
                        order_id, intent_id, mode, action, card_slug, player_slug, club_slug, league_slug,
                        rarity, price_eur, fee_eur, slippage_eur, status, created_at, settled_at, in_season
                    ) VALUES (?, ?, 'paper', ?, ?, ?, ?, ?, ?, ?, 0.0, 0.0, 'unfilled', ?, ?, ?)
                    """,
                    (
                        order_id,
                        intent.intent_id,
                        intent.action.value,
                        intent.card_slug,
                        intent.player_slug,
                        intent.club_slug,
                        intent.league_slug,
                        intent.rarity.value,
                        intent.price_eur,
                        now,
                        now,
                        None if intent.in_season is None else int(bool(intent.in_season)),
                    ),
                )
            self.audit.log("paper_order_unfilled", "paper", "paper_broker", "unfilled", {"order_id": order_id})
            return {"executed": False, "status": "unfilled", "order_id": order_id}

        slippage_eur = round(intent.price_eur * (slippage_bps / 10_000.0), 4)
        entry_fx_fee_eur = round(intent.price_eur * (self.config.fx_spread_bps / 10_000.0), 4)
        effective_entry = round(intent.price_eur + slippage_eur, 4)
        exit_target = round(
            target_exit_eur if target_exit_eur is not None else max(intent.market_median_eur, effective_entry * 1.18),
            4,
        )
        position_id = f"paper-pos-{uuid4().hex[:10]}"

        self.db.save_trade_intent(intent, status="executed_paper", mode=ExecutionMode.PAPER.value)
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO orders (
                    order_id, intent_id, mode, action, card_slug, player_slug, club_slug, league_slug,
                    rarity, price_eur, fee_eur, slippage_eur, status, created_at, settled_at, in_season, position_id
                ) VALUES (?, ?, 'paper', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'filled', ?, ?, ?, ?)
                """,
                (
                    order_id,
                    intent.intent_id,
                    intent.action.value,
                    intent.card_slug,
                    intent.player_slug,
                    intent.club_slug,
                    intent.league_slug,
                    intent.rarity.value,
                    effective_entry,
                    entry_fx_fee_eur,
                    slippage_eur,
                    now,
                    now,
                    None if intent.in_season is None else int(bool(intent.in_season)),
                    position_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO positions (
                    position_id, mode, card_slug, player_slug, club_slug, league_slug, rarity,
                    entry_price_eur, entry_fee_eur, target_exit_eur, current_floor_eur, status,
                    opened_at, in_season, order_id
                ) VALUES (?, 'paper', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?)
                """,
                (
                    position_id,
                    intent.card_slug,
                    intent.player_slug,
                    intent.club_slug,
                    intent.league_slug,
                    intent.rarity.value,
                    effective_entry,
                    entry_fx_fee_eur,
                    exit_target,
                    intent.market_floor_eur,
                    now,
                    None if intent.in_season is None else int(bool(intent.in_season)),
                    order_id,
                ),
            )

        self.audit.log(
            "paper_buy_filled",
            "paper",
            "paper_broker",
            "filled",
            {
                "order_id": order_id,
                "position_id": position_id,
                "card_slug": intent.card_slug,
                "entry_price_eur": effective_entry,
                "entry_fee_eur": entry_fx_fee_eur,
                "target_exit_eur": exit_target,
            },
        )
        return {
            "executed": True,
            "status": "filled",
            "order_id": order_id,
            "position_id": position_id,
            "entry_price_eur": effective_entry,
            "target_exit_eur": exit_target,
        }

    def mark_and_settle(
        self,
        floor_by_player: Mapping[Any, float],
        *,
        as_of: datetime | None = None,
        exit_bid_discount: float = 0.03,
    ) -> list[dict[str, Any]]:
        """Update open paper positions with latest market floors and close hit targets / stop-loss / expired."""
        now = as_of or utc_now()
        open_positions = self.db.get_open_positions(ExecutionMode.PAPER.value)
        closed_events: list[dict[str, Any]] = []

        for pos in open_positions:
            player_slug = pos["player_slug"]
            season_flag = pos.get("in_season") if isinstance(pos, dict) else None
            composite_key = (player_slug, str(pos["rarity"]), bool(season_flag)) if season_flag is not None else None
            season_key = (player_slug, bool(season_flag)) if season_flag is not None else None
            if composite_key is not None and composite_key in floor_by_player:
                new_floor = float(floor_by_player[composite_key])
            elif season_key is not None and season_key in floor_by_player:
                new_floor = float(floor_by_player[season_key])
            else:
                new_floor = float(floor_by_player.get(player_slug, pos["current_floor_eur"]))
            opened_at = datetime.fromisoformat(pos["opened_at"])
            held_days = (now - opened_at).total_seconds() / 86400.0

            # Conservative executable exit price (bid-side floor discount)
            executable_exit = round(new_floor * (1.0 - exit_bid_discount), 4)
            stop_loss_level = pos["entry_price_eur"] * (1.0 - self.config.stop_loss_floor_drop_pct)

            close_reason: str | None = None
            if new_floor >= pos["target_exit_eur"]:
                close_reason = "take_profit_target_hit"
            elif new_floor <= stop_loss_level:
                close_reason = "stop_loss_floor_drop"
            elif held_days >= self.config.max_holding_days:
                close_reason = "max_holding_period_exit"

            if close_reason is None:
                with self.db.connect() as conn:
                    conn.execute(
                        "UPDATE positions SET current_floor_eur = ? WHERE position_id = ?",
                        (new_floor, pos["position_id"]),
                    )
                continue

            exit_fee_eur = round(executable_exit * (self.config.market_fee_bps / 10_000.0), 4)
            total_cost = float(pos["entry_price_eur"]) + float(pos["entry_fee_eur"])
            realized_pnl = round((executable_exit - exit_fee_eur) - total_cost, 4)

            with self.db.connect() as conn:
                conn.execute(
                    """
                    UPDATE positions
                    SET current_floor_eur = ?, status = 'closed', closed_at = ?,
                        exit_price_eur = ?, exit_fee_eur = ?, realized_pnl_eur = ?
                    WHERE position_id = ?
                    """,
                    (new_floor, now.isoformat(), executable_exit, exit_fee_eur, realized_pnl, pos["position_id"]),
                )
                prev_row = conn.execute(
                    "SELECT cumulative_pnl_eur FROM pnl_ledger WHERE mode = 'paper' ORDER BY id DESC LIMIT 1"
                ).fetchone()
                prev_cum = float(prev_row["cumulative_pnl_eur"]) if prev_row else 0.0
                new_cum = round(prev_cum + realized_pnl, 4)
                conn.execute(
                    """
                    INSERT INTO pnl_ledger (mode, position_id, event_type, amount_eur, cumulative_pnl_eur, recorded_at)
                    VALUES ('paper', ?, 'realized_trade', ?, ?, ?)
                    """,
                    (pos["position_id"], realized_pnl, new_cum, now.isoformat()),
                )

            event = {
                "position_id": pos["position_id"],
                "card_slug": pos["card_slug"],
                "reason": close_reason,
                "exit_price_eur": executable_exit,
                "exit_fee_eur": exit_fee_eur,
                "realized_pnl_eur": realized_pnl,
            }
            closed_events.append(event)
            self.audit.log("paper_position_closed", "paper", "paper_broker", close_reason, event)

        return closed_events

    def performance_summary(self) -> dict[str, Any]:
        """Compute realized/unrealized P&L, win rate, profit factor, and max drawdown."""
        closed = self.db.get_closed_positions(ExecutionMode.PAPER.value)
        open_pos = self.db.get_open_positions(ExecutionMode.PAPER.value)

        pnls = [float(p["realized_pnl_eur"] or 0.0) for p in reversed(closed)]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]

        realized_total = round(sum(pnls), 4)
        unrealized_total = round(
            sum(
                float(p["current_floor_eur"]) * (1.0 - self.config.market_fee_bps / 10_000.0)
                - (float(p["entry_price_eur"]) + float(p["entry_fee_eur"]))
                for p in open_pos
            ),
            4,
        )

        # Max drawdown along realized equity curve
        equity = 0.0
        peak = 0.0
        max_dd = 0.0
        for pnl in pnls:
            equity += pnl
            peak = max(peak, equity)
            dd = peak - equity
            max_dd = max(max_dd, dd)

        gross_profit = sum(wins)
        gross_loss = abs(sum(losses))
        profit_factor = round(gross_profit / gross_loss, 3) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)

        return {
            "mode": "paper",
            "closed_trades": len(closed),
            "open_positions": len(open_pos),
            "win_rate": round(len(wins) / len(closed), 4) if closed else 0.0,
            "realized_pnl_eur": realized_total,
            "unrealized_pnl_eur": unrealized_total,
            "total_pnl_eur": round(realized_total + unrealized_total, 4),
            "max_drawdown_eur": round(max_dd, 4),
            "profit_factor": profit_factor,
            "deployed_eur": round(sum(float(p["entry_price_eur"]) for p in open_pos), 4),
        }
