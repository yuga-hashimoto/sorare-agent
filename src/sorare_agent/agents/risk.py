"""Risk agent: deterministic HardGuardrails pass over candidate intents."""

from __future__ import annotations

from typing import Any

from sorare_agent.models import TradeIntent


class RiskAgent:
    name = "risk"

    def __init__(self, guardrails: Any) -> None:
        self.guardrails = guardrails

    async def run(self, *, intents: list[TradeIntent]) -> dict[str, Any]:
        checks: list[dict[str, Any]] = []
        approved: list[TradeIntent] = []
        blocked = 0
        for intent in intents:
            decision = self.guardrails.evaluate_trade(intent, is_live_send=False, actor="agent:risk")
            checks.append(
                {
                    "intent_id": intent.intent_id,
                    "card_slug": intent.card_slug,
                    "action": intent.action.value,
                    "strategy": intent.strategy,
                    "allowed": decision.allowed,
                    "reasons": decision.reasons,
                }
            )
            if decision.allowed:
                approved.append(intent)
            else:
                blocked += 1
        return {"checks": checks, "approved_intents": approved, "blocked": blocked}
