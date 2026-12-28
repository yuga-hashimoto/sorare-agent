"""Execution agent: thin wrapper around the OrderExecutor choke point."""

from __future__ import annotations

from typing import Any

from sorare_agent.models import TradeIntent


class ExecutionAgent:
    name = "execution"

    def __init__(self, executor: Any) -> None:
        self.executor = executor

    async def run(
        self,
        *,
        intents: list[TradeIntent],
        dry_run: bool = False,
    ) -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        for intent in intents:
            if dry_run:
                results.append(
                    {
                        "intent_id": intent.intent_id,
                        "card_slug": intent.card_slug,
                        "strategy": intent.strategy,
                        "executed": False,
                        "status": "dry_run",
                    }
                )
                continue
            result = await self.executor.process_intent(intent, actor="agent:execution")
            results.append(result)
        return {
            "results": results,
            "executed_count": sum(1 for r in results if r.get("executed")),
            "dry_run": dry_run,
        }
