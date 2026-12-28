"""Scan pipeline built on the shared agent implementations (Scout/Evidence/Valuation/Risk/Execution)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sorare_agent.agents.evidence import EvidenceAgent
from sorare_agent.agents.execution import ExecutionAgent
from sorare_agent.agents.risk import RiskAgent
from sorare_agent.agents.scout import ScoutAgent
from sorare_agent.agents.valuation import ValuationAgent
from sorare_agent.config import AgentConfig
from sorare_agent.models import utc_now
from sorare_agent.storage.db import Database


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def run_scan_pipeline(
    client: Any,
    db: Database,
    config: AgentConfig,
    executor: Any,
    *,
    limit: int = 20,
    strategy: str = "taker",
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    ref = _aware(now or utc_now())
    scout_result = await ScoutAgent(config, db).run(client, limit=limit, now=ref)
    groups = scout_result.groups()
    evidence_result = await EvidenceAgent(config, db).run(
        client,
        groups=groups,
        rates=scout_result.rates,
        now=ref,
    )
    valuation_result = await ValuationAgent(config, db).run(
        groups=groups,
        evidence=evidence_result.evidence,
        strategy=strategy,
        live_fee_bps=scout_result.live_fee_bps,
        now=ref,
        client=client,
        rates=scout_result.rates,
    )
    intents = list(valuation_result.get("intents") or [])
    guardrails = getattr(executor, "guardrails", None)
    if guardrails is not None:
        risk_result = await RiskAgent(guardrails).run(intents=intents)
        intents = list(risk_result["approved_intents"])
    open_cards = {
        str(p.get("card_slug"))
        for p in db.get_open_positions(config.mode.value)
    }
    intents = [
        intent
        for intent in intents
        if intent.strategy == "maker" or intent.card_slug not in open_cards
    ]
    execution_result = await ExecutionAgent(executor).run(intents=intents, dry_run=dry_run)
    group_summaries = [
        {
            "player_slug": player_slug,
            "rarity": rarity.value,
            "in_season": in_season,
            "listings": len(listings),
            "sales": len(evidence_result.evidence.get((player_slug, rarity, in_season), {}).get("sales", [])),
            "floor_eur": evidence_result.evidence.get((player_slug, rarity, in_season), {}).get("floor"),
        }
        for (player_slug, rarity, in_season), listings in groups.items()
    ]
    return {
        "scanned_limited": scout_result.scanned_limited,
        "passed_ev_candidates": int(valuation_result.get("passed", 0)),
        "groups": len(groups),
        "requests_used": evidence_result.requests_used,
        "errors": scout_result.errors + evidence_result.errors,
        "mode": config.mode.value,
        "strategy": strategy,
        "dry_run": dry_run,
        "executions": execution_result["results"],
        "group_summaries": group_summaries,
        "coverage_partial": scout_result.coverage_partial,
        "resume_cursor": scout_result.resume_cursor,
        "updated_after": scout_result.updated_after,
    }
