"""Deterministic hard guardrails that cannot be overridden by LLM output.

Enforces:
- Kill switch (STOP file)
- Circuit breaker (consecutive API errors / auth errors / price anomalies)
- 3-mode separation (paper blocks all live sends; approval requires human signoff; auto requires double lock)
- Per-trade max amount (€20), total budget (€100), daily trades, daily spend, daily loss stop (€15)
- Anti-mislisting guard (blocks listing below configured ratio of market median)
- Concentration caps (per player / club / league)
"""

from __future__ import annotations

from sorare_agent.config import AgentConfig, ExecutionMode
from sorare_agent.models import GuardrailDecision, TradeAction, TradeIntent
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.storage.db import Database


class HardGuardrails:
    """Final deterministic safety gate for all trade and lineup write intents."""

    def __init__(self, config: AgentConfig, db: Database, audit: AuditLogger) -> None:
        self.config = config
        self.db = db
        self.audit = audit

    def evaluate_trade(
        self,
        intent: TradeIntent,
        *,
        is_live_send: bool = False,
        human_approved: bool = False,
        actor: str = "engine",
    ) -> GuardrailDecision:
        reasons: list[str] = []
        mode = self.config.mode

        # 1. Kill switch file (STOP)
        if self.config.is_kill_switch_active:
            reasons.append(f"Kill switch active ({self.config.kill_switch_file} exists)")

        # 2. Circuit breaker
        cb = self.db.get_circuit_breaker()
        if int(cb.get("tripped", 0)) == 1:
            reasons.append(f"Circuit breaker tripped: {cb.get('reason') or 'unknown'}")

        # 3. Execution mode & double-lock enforcement
        if is_live_send:
            if mode == ExecutionMode.PAPER:
                reasons.append("MODE=paper physically blocks all live Sorare transactions")
            elif mode == ExecutionMode.APPROVAL and not human_approved:
                reasons.append("MODE=approval requires explicit human approval before signing/sending")
            elif mode == ExecutionMode.AUTO and not self.config.is_auto_double_locked_open:
                reasons.append(
                    "MODE=auto double-lock not satisfied (requires SORARE_CONFIRM_AUTO_TRADING phrase and active guardrails)"
                )

        # 4. Price anomaly guard (protect against bad API/oracle prices)
        if intent.market_median_eur > 0:
            deviation = abs(intent.price_eur - intent.market_median_eur) / intent.market_median_eur
            if intent.action in (TradeAction.BUY_OFFER, TradeAction.BID_AUCTION) and deviation > self.config.anomaly_price_deviation_ratio:
                reasons.append(
                    f"Abnormal price deviation ({deviation:.0%} vs median €{intent.market_median_eur:.2f}); manual review required"
                )

        # 5. Buy / Bid risk limits
        if intent.action in (TradeAction.BUY_OFFER, TradeAction.BID_AUCTION):
            if intent.price_eur > self.config.max_trade_eur:
                reasons.append(
                    f"Order €{intent.price_eur:.2f} exceeds max single trade limit €{self.config.max_trade_eur:.2f}"
                )

            stats = self.db.get_daily_stats(mode.value)
            if stats["trade_count"] >= self.config.max_daily_trades:
                reasons.append(
                    f"Daily trade count {stats['trade_count']} reached limit {self.config.max_daily_trades}"
                )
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

            # Concentration caps (player / club / league)
            open_positions = self.db.get_open_positions(mode.value)
            player_exp = sum(p["entry_price_eur"] for p in open_positions if p["player_slug"] == intent.player_slug)
            club_exp = sum(p["entry_price_eur"] for p in open_positions if p["club_slug"] == intent.club_slug)
            league_exp = sum(p["entry_price_eur"] for p in open_positions if p["league_slug"] == intent.league_slug)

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

        # 6. Anti-mislisting guard (selling far below market median/floor)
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
        requires_approval = mode == ExecutionMode.APPROVAL and not human_approved
        decision = GuardrailDecision(
            allowed=allowed,
            mode=mode.value,
            requires_human_approval=requires_approval,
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

    def evaluate_live_lineup_submit(self, *, human_approved: bool = False, actor: str = "engine") -> GuardrailDecision:
        reasons: list[str] = []
        mode = self.config.mode

        if self.config.is_kill_switch_active:
            reasons.append(f"Kill switch active ({self.config.kill_switch_file} exists)")

        cb = self.db.get_circuit_breaker()
        if int(cb.get("tripped", 0)) == 1:
            reasons.append(f"Circuit breaker tripped: {cb.get('reason') or 'unknown'}")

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
