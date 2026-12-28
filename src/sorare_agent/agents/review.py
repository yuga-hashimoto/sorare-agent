"""Review agent: performance summary plus GO/NO-GO readiness evaluation."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sorare_agent.config import AgentConfig
from sorare_agent.storage.db import Database
from sorare_agent.trading.readiness import evaluate_readiness


class ReviewAgent:
    name = "review"

    def __init__(self, config: AgentConfig, db: Database, broker: Any) -> None:
        self.config = config
        self.db = db
        self.broker = broker

    async def run(self, *, now: datetime | None = None) -> dict[str, Any]:
        ref = now if now is not None and now.tzinfo is not None else datetime.now(UTC)
        summary = self.broker.performance_summary()
        readiness = evaluate_readiness(self.db, self.config, now=ref)
        return {
            "performance_summary": summary,
            "readiness": readiness,
            "status": readiness["status"],
        }
