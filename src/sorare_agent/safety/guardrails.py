"""Deterministic hard guardrails that cannot be overridden by LLM output.

Enforces:
- Kill switch (STOP file)
- Circuit breaker (consecutive API errors / auth errors / price anomalies)
- 3-mode separation (paper blocks all live sends; approval requires human signoff; auto requires double lock)
- Per-trade max amount (€20), total budget (€100), daily trades, daily spend, daily loss stop (€15)
- Anti-mislisting guard (blocks listing below configured ratio of market median)
- Concentration caps (per player / club / league)
- Atomic pre-mutation budget reservations shared by approval and auto (live pool), separate from paper
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sorare_agent.config import AgentConfig, ExecutionMode
from sorare_agent.models import GuardrailDecision, TradeAction, TradeIntent, is_maker_intent, utc_now
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.storage.db import Database

BUY_ACTIONS = (TradeAction.BUY_OFFER, TradeAction.BID_AUCTION)


class HardGuardrails:
    """Final deterministic safety gate for all trade and lineup write intents."""

    def __init__(self, config: AgentConfig, db: Database, audit: AuditLogger) -> None:
        self.config = config
        self.db = db
        self.audit = audit

    def _common_reasons(self, cb: dict[str, Any]) -> list[str]:
        reasons: list[str] = []
        if self.config.is_kill_switch_active:
            reasons.append(f"Kill switch active ({self.config.kill_switch_file} exists)")
        if int(cb.get("tripped", 0)) == 1:
            reasons.append(f"Circuit breaker tripped: {cb.get('reason') or 'unknown'}")
        return reasons

    def _buy_limit_reasons(
        self,
        intent: TradeIntent,
        stats: dict[str, float | int],
        exposure: dict[str, Any],
    ) -> list[str]:
        reasons: list[str] = []
        if intent.price_eur > self.config.max_trade_eur:
            reasons.append(
                f"Order €{intent.price_eur:.2f} exceeds max single trade limit €{self.config.max_trade_eur:.2f}"
            )
        if stats["trade_count"] >= self.config.max_daily_trades:
            reasons.append(f"Daily trade count {stats['trade_count']} reached limit {self.config.max_daily_trades}")
        if stats["spend_eur"] + intent.price_eur > self.config.max_daily_spend_eur:
            reasons.append(
                f"Daily spend €{stats['spend_eur'] + intent.price_eur:.2f} exceeds limit €{self.config.max_daily_spend_eur:.2f}"
            )
        if stats["deployed_eur"] + intent.price_eur > self.config.max_budget_eur:
            reasons.append(
                f"Total deployed €{stats['deployed_eur'] + intent.price_eur:.2f} exceeds max budget €{self.config.max_budget_eur:.2f}"
            )
        if stats["daily_loss_eur"] >= self.config.max_daily_loss_eur:
            reasons.append(
                f"Daily loss €{stats['daily_loss_eur']:.2f} hit drawdown stop €{self.config.max_daily_loss_eur:.2f}"
            )

        by_player = exposure["by_player"]
        by_club = exposure["by_club"]
        by_league = exposure["by_league"]
        player_exp = float(by_player.get(intent.player_slug, 0.0))
        club_exp = float(by_club.get(intent.club_slug, 0.0))
        league_exp = float(by_league.get(intent.league_slug, 0.0))
        if player_exp + intent.price_eur > self.config.max_per_player_eur:
            reasons.append(
                f"Player concentration €{player_exp + intent.price_eur:.2f} exceeds cap €{self.config.max_per_player_eur:.2f}"
            )
        if intent.club_slug != "unknown" and club_exp + intent.price_eur > self.config.max_per_club_eur:
            reasons.append(
                f"Club concentration €{club_exp + intent.price_eur:.2f} exceeds cap €{self.config.max_per_club_eur:.2f}"
            )
        if intent.league_slug != "unknown" and league_exp + intent.price_eur > self.config.max_per_league_eur:
            reasons.append(
                f"League concentration €{league_exp + intent.price_eur:.2f} exceeds cap €{self.config.max_per_league_eur:.2f}"
            )
        return reasons

    def evaluate_trade(
        self,
        intent: TradeIntent,
        *,
        is_live_send: bool = False,
        human_approved: bool = False,
        actor: str = "engine",
    ) -> GuardrailDecision:
        mode = self.config.mode
        reasons = self._common_reasons(self.db.get_circuit_breaker())
        if is_maker_intent(intent) and (mode != ExecutionMode.PAPER or is_live_send):
            reasons.append(f"maker strategy is paper-only; refused in MODE={mode.value}")

        if is_live_send:
            if mode == ExecutionMode.PAPER:
                reasons.append("MODE=paper physically blocks all live Sorare transactions")
            elif mode == ExecutionMode.APPROVAL and not human_approved:
                reasons.append("MODE=approval requires explicit human approval before signing/sending")
            elif mode == ExecutionMode.AUTO and not self.config.is_auto_double_locked_open:
                reasons.append(
                    "MODE=auto double-lock not satisfied (requires SORARE_CONFIRM_AUTO_TRADING phrase and active guardrails)"
                )

        if intent.market_median_eur > 0:
            deviation = abs(intent.price_eur - intent.market_median_eur) / intent.market_median_eur
            if intent.action in BUY_ACTIONS and deviation > self.config.anomaly_price_deviation_ratio:
                reasons.append(
                    f"Abnormal price deviation ({deviation:.0%} vs median €{intent.market_median_eur:.2f}); manual review required"
                )

        if intent.action in BUY_ACTIONS:
            stats = self.db.get_daily_stats(mode.value)
            exposure = self.db.get_concentration_exposure(mode.value)
            reasons.extend(self._buy_limit_reasons(intent, stats, exposure))
            if is_live_send and mode == ExecutionMode.AUTO:
                from sorare_agent.trading.readiness import strategy_readiness_status

                ready, readiness_reasons = strategy_readiness_status(self.db, self.config, intent.strategy)
                if not ready:
                    reasons.append(
                        f"MODE=auto live buys require readiness GO for strategy '{intent.strategy}'"
                        + (f": {'; '.join(readiness_reasons[:2])}" if readiness_reasons else "")
                    )

        if intent.action == TradeAction.LIST_FOR_SALE:
            min_allowed_median = intent.market_median_eur * self.config.min_listing_ratio_to_median
            min_allowed_floor = intent.market_floor_eur * 0.85
            min_allowed = max(min_allowed_median, min_allowed_floor)
            if intent.price_eur < min_allowed:
                reasons.append(
                    f"Mislisting guard: sell price €{intent.price_eur:.2f} is below safe threshold €{min_allowed:.2f} "
                    f"(median €{intent.market_median_eur:.2f}, floor €{intent.market_floor_eur:.2f})"
                )

        allowed = len(reasons) == 0
        decision = GuardrailDecision(
            allowed=allowed,
            mode=mode.value,
            requires_human_approval=mode == ExecutionMode.APPROVAL and not human_approved,
            reasons=reasons,
        )
        self.audit.log(
            event_type="guardrail_trade_check",
            mode=mode.value,
            actor=actor,
            decision="allow" if allowed else "block",
            payload={
                "intent_id": intent.intent_id,
                "action": intent.action.value,
                "card_slug": intent.card_slug,
                "price_eur": intent.price_eur,
                "is_live_send": is_live_send,
                "human_approved": human_approved,
                "reasons": reasons,
            },
        )
        return decision

    def reserve_live_order(
        self,
        intent: TradeIntent,
        *,
        order_id: str,
        now: datetime | None = None,
        actor: str = "engine",
    ) -> GuardrailDecision:
        """Atomically re-check live caps and insert a 'submitting' order reservation.

        Runs inside ONE BEGIN IMMEDIATE transaction so concurrent reservations cannot
        both pass hard caps. Approval and auto share the same live pool.
        """
        reasons: list[str] = []
        if self.config.mode == ExecutionMode.AUTO and intent.action in BUY_ACTIONS:
            from sorare_agent.trading.readiness import strategy_readiness_status

            ready, readiness_reasons = strategy_readiness_status(self.db, self.config, intent.strategy)
            if not ready:
                reasons.append(
                    f"MODE=auto live buys require readiness GO for strategy '{intent.strategy}'"
                    + (f": {'; '.join(readiness_reasons[:2])}" if readiness_reasons else "")
                )
        reserved = False
        with self.db.immediate_connect() as conn:
            cb_row = conn.execute("SELECT * FROM circuit_breaker_state WHERE id = 1").fetchone()
            cb = dict(cb_row) if cb_row else {"tripped": 0, "reason": ""}
            reasons.extend(self._common_reasons(cb))
            if not reasons and intent.action in BUY_ACTIONS:
                stats = self.db.get_daily_stats(self.config.mode.value, day_utc=now, conn=conn)
                exposure = self.db.get_concentration_exposure(self.config.mode.value, conn=conn)
                reasons.extend(self._buy_limit_reasons(intent, stats, exposure))
            if not reasons:
                self.db.insert_order_row(
                    conn,
                    order_id=order_id,
                    intent=intent,
                    mode=self.config.mode.value,
                    status="submitting",
                    created_at=(now or utc_now()).isoformat(),
                )
                reserved = True

        allowed = len(reasons) == 0 and reserved
        decision = GuardrailDecision(
            allowed=allowed,
            mode=self.config.mode.value,
            requires_human_approval=False,
            reasons=reasons if not allowed else [],
        )
        self.audit.log(
            event_type="order_budget_reservation",
            mode=self.config.mode.value,
            actor=actor,
            decision="reserved" if allowed else "blocked",
            payload={
                "intent_id": intent.intent_id,
                "order_id": order_id,
                "price_eur": intent.price_eur,
                "reasons": decision.reasons,
            },
        )
        return decision

    def evaluate_live_lineup_submit(self, *, human_approved: bool = False, actor: str = "engine") -> GuardrailDecision:
        reasons = self._common_reasons(self.db.get_circuit_breaker())
        mode = self.config.mode
        if mode == ExecutionMode.PAPER:
            reasons.append("MODE=paper blocks live So5 lineup submission")
        elif mode == ExecutionMode.APPROVAL and not human_approved:
            reasons.append("MODE=approval requires explicit human approval before submitting So5 lineup")
        elif mode == ExecutionMode.AUTO and not self.config.is_auto_double_locked_open:
            reasons.append("MODE=auto double-lock not satisfied for live So5 lineup submission")

        allowed = len(reasons) == 0
        decision = GuardrailDecision(
            allowed=allowed,
            mode=mode.value,
            requires_human_approval=(mode == ExecutionMode.APPROVAL and not human_approved),
            reasons=reasons,
        )
        self.audit.log(
            event_type="guardrail_lineup_check",
            mode=mode.value,
            actor=actor,
            decision="allow" if allowed else "block",
            payload={"human_approved": human_approved, "reasons": reasons},
        )
        return decision
