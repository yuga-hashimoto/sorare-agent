"""Run-cycle orchestrator: Scout -> Evidence -> Valuation -> Risk -> Execution -> Exit -> Review."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sorare_agent.agents.base import record_decision, to_jsonable
from sorare_agent.agents.evidence import EvidenceAgent
from sorare_agent.agents.execution import ExecutionAgent
from sorare_agent.agents.exit import ExitAgent
from sorare_agent.agents.review import ReviewAgent
from sorare_agent.agents.risk import RiskAgent
from sorare_agent.agents.scout import ScoutAgent
from sorare_agent.agents.valuation import ValuationAgent
from sorare_agent.config import AgentConfig, ExecutionMode
from sorare_agent.models import Rarity
from sorare_agent.services.market_evidence import fetch_group_floor, fetch_group_sales
from sorare_agent.services.sync import fetch_market_parameters
from sorare_agent.storage.db import Database


async def _refresh_and_settle_paper(
    client: Any,
    config: AgentConfig,
    db: Database,
    broker: Any,
    *,
    now: datetime,
) -> dict[str, Any]:
    keys: list[tuple[str, Rarity, bool]] = []
    for pos in db.get_open_positions(ExecutionMode.PAPER.value):
        raw_season = pos.get("in_season")
        if raw_season is None:
            continue
        keys.append(
            (
                str(pos["player_slug"]),
                Rarity(str(pos.get("rarity") or config.rarity)),
                bool(raw_season),
            )
        )
    with db.connect() as conn:
        active_rows = conn.execute(
            "SELECT player_slug, rarity, in_season FROM paper_listings WHERE status = 'active'"
        ).fetchall()
        bid_rows = conn.execute(
            "SELECT player_slug, rarity, in_season FROM paper_maker_orders WHERE status = 'open'"
        ).fetchall()
    for table_rows in (active_rows, bid_rows):
        for row in table_rows:
            raw_season = row["in_season"]
            keys.append(
                (
                    str(row["player_slug"]),
                    Rarity(str(row["rarity"])),
                    bool(raw_season) if raw_season is not None else True,
                )
            )
    unique_keys = list(dict.fromkeys(keys))
    rates: dict[str, Any] = {}
    fee_bps: int | None = None
    try:
        rates, fee_bps = await fetch_market_parameters(client)
    except Exception:  # noqa: BLE001
        rates, fee_bps = {}, None
    if fee_bps is not None:
        db.set_market_fee_bps(fee_bps)
    requests_used = 0
    errors: list[dict[str, Any]] = []
    budget = config.scan_request_budget
    for player_slug, rarity, in_season in unique_keys:
        if requests_used < budget:
            requests_used += 1
            try:
                errors.extend(
                    await fetch_group_sales(
                        client,
                        db,
                        player_slug=player_slug,
                        rarity=rarity,
                        in_season=in_season,
                        rates=rates,
                        lookback_days=config.scan_sales_lookback_days,
                        now=now,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                errors.append({"player_slug": player_slug, "error": str(exc)})
        if requests_used < budget:
            requests_used += 1
            try:
                await fetch_group_floor(
                    client,
                    db,
                    player_slug=player_slug,
                    rarity=rarity,
                    in_season=in_season,
                    rates=rates,
                    now=now,
                )
            except Exception as exc:  # noqa: BLE001
                errors.append({"player_slug": player_slug, "error": str(exc)})
    floors: dict[tuple[str, str, bool], float] = {}
    for player_slug, rarity, in_season in unique_keys:
        obs = db.get_latest_floor_observation(
            player_slug, rarity, in_season, floor_only=True
        )
        if obs is not None:
            floors[(player_slug, rarity.value, in_season)] = float(obs["floor_price_eur"])
    closed_events = broker.mark_and_settle(floors, as_of=now)
    return {
        "active_groups": len(unique_keys),
        "requests_used": requests_used,
        "floors_used": len(floors),
        "closed_events": closed_events,
        "errors": errors,
        "rates": rates,
        "live_fee_bps": fee_bps,
    }


async def run_cycle(
    client: Any,
    config: AgentConfig,
    db: Database,
    audit: Any,
    guardrails: Any,
    broker: Any,
    executor: Any,
    *,
    limit: int = 20,
    dry_run: bool = False,
    strategy: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    if now is None:
        ref = datetime.now(UTC)
    else:
        ref = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    cycle_id = f"cycle-{uuid4().hex[:10]}"
    if strategy is None:
        strategy = "both" if config.mode == ExecutionMode.PAPER else "taker"
    decisions: list[dict[str, Any]] = []
    buys_stopped = False
    current_agent = "scout"
    paper_settlement: dict[str, Any] = {}
    remaining_budget = config.scan_request_budget
    scout_rates: dict[str, Any] = {}
    scout_fee_bps: int | None = None

    if config.mode == ExecutionMode.PAPER:
        try:
            paper_settlement = await _refresh_and_settle_paper(
                client, config, db, broker, now=ref
            )
            remaining_budget = max(
                0, config.scan_request_budget - int(paper_settlement.get("requests_used", 0))
            )
            scout_rates = dict(paper_settlement.get("rates") or {})
            scout_fee_bps = paper_settlement.get("live_fee_bps")
        except Exception as exc:  # noqa: BLE001
            buys_stopped = True
            decisions.append(
                record_decision(
                    db,
                    cycle_id=cycle_id,
                    agent="settlement",
                    action="failed",
                    inputs={"mode": config.mode.value},
                    output={"error_type": type(exc).__name__, "error": str(exc)},
                    reason=f"Paper refresh/settlement failed: {type(exc).__name__}: {exc}",
                )
            )

    scout_result: Any = None
    evidence_result: Any = None
    valuation_result: dict[str, Any] = {}
    risk_result: dict[str, Any] = {}
    execution_result: dict[str, Any] = {}

    try:
        current_agent = "scout"
        scout = ScoutAgent(config, db)
        scout_result = await scout.run(client, limit=limit, now=ref)
        scout_rates = scout_rates or scout_result.rates
        scout_fee_bps = scout_fee_bps if scout_fee_bps is not None else scout_result.live_fee_bps
        decisions.append(
            record_decision(
                db,
                cycle_id=cycle_id,
                agent="scout",
                action="ok",
                inputs={"limit": limit, "max_pages": config.scan_max_pages},
                output={
                    "scanned_limited": scout_result.scanned_limited,
                    "listings": len(scout_result.listings),
                    "pages": scout_result.pages,
                    "updated_after": scout_result.updated_after,
                    "coverage_partial": scout_result.coverage_partial,
                    "resume_cursor": scout_result.resume_cursor,
                    "errors": scout_result.errors,
                },
                reason=f"Scanned {scout_result.scanned_limited} Limited offers across {scout_result.pages} page(s)",
            )
        )

        current_agent = "evidence"
        evidence_agent = EvidenceAgent(config, db)
        evidence_result = await evidence_agent.run(
            client,
            groups=scout_result.groups(),
            rates=scout_result.rates,
            request_budget=remaining_budget,
            now=ref,
        )
        decisions.append(
            record_decision(
                db,
                cycle_id=cycle_id,
                agent="evidence",
                action="ok",
                inputs={"groups": len(scout_result.groups()), "request_budget": config.scan_request_budget},
                output={
                    "groups": len(evidence_result.evidence),
                    "requests_used": evidence_result.requests_used,
                    "errors": evidence_result.errors,
                },
                reason=(
                    f"Gathered fresh same-season evidence for {len(evidence_result.evidence)} group(s) "
                    f"using {evidence_result.requests_used} request(s)"
                ),
            )
        )

        current_agent = "valuation"
        valuation_agent = ValuationAgent(config, db)
        valuation_result = await valuation_agent.run(
            groups=scout_result.groups(),
            evidence=evidence_result.evidence,
            strategy=strategy,
            live_fee_bps=scout_fee_bps,
            now=ref,
            client=client,
            rates=scout_rates,
        )
        candidate_intents = list(valuation_result.get("intents") or [])
        decisions.append(
            record_decision(
                db,
                cycle_id=cycle_id,
                agent="valuation",
                action="ok",
                inputs={"strategy": strategy, "evaluated": valuation_result.get("evaluated", 0)},
                output={
                    "passed": valuation_result.get("passed", 0),
                    "opportunities": valuation_result.get("opportunities", []),
                },
                reason=(
                    f"Evaluated {valuation_result.get('evaluated', 0)} listing(s); "
                    f"{valuation_result.get('passed', 0)} passed evidence thresholds"
                ),
            )
        )

        current_agent = "risk"
        risk_agent = RiskAgent(guardrails)
        risk_result = await risk_agent.run(intents=candidate_intents)
        decisions.append(
            record_decision(
                db,
                cycle_id=cycle_id,
                agent="risk",
                action="ok" if not risk_result["blocked"] else "blocked_some",
                inputs={"intents": len(candidate_intents)},
                output={"checks": risk_result["checks"], "blocked": risk_result["blocked"]},
                reason=(
                    f"HardGuardrails allowed {len(risk_result['approved_intents'])} of "
                    f"{len(candidate_intents)} intent(s)"
                ),
            )
        )

        current_agent = "execution"
        execution_agent = ExecutionAgent(executor)
        execution_result = await execution_agent.run(
            intents=risk_result["approved_intents"], dry_run=dry_run
        )
        decisions.append(
            record_decision(
                db,
                cycle_id=cycle_id,
                agent="execution",
                action="dry_run" if dry_run else "ok",
                inputs={"intents": len(risk_result["approved_intents"]), "dry_run": dry_run},
                output=execution_result,
                reason=(
                    "Dry-run: orders were not submitted"
                    if dry_run
                    else f"Submitted {len(risk_result['approved_intents'])} intent(s); "
                    f"{execution_result['executed_count']} executed"
                ),
            )
        )
    except Exception as exc:  # noqa: BLE001 - one agent failure stops buys but exits/review still run
        buys_stopped = True
        decisions.append(
            record_decision(
                db,
                cycle_id=cycle_id,
                agent=current_agent,
                action="failed",
                inputs={"limit": limit, "strategy": strategy},
                output={"error_type": type(exc).__name__, "error": str(exc)},
                reason=f"Buy pipeline stopped because {current_agent} failed: {type(exc).__name__}: {exc}",
            )
        )
        if audit is not None:
            audit.log(
                "agent_failure",
                config.mode.value,
                f"agent:{current_agent}",
                "buys_stopped",
                {"cycle_id": cycle_id, "error": str(exc)},
            )

    try:
        exit_result = await ExitAgent(config, db, executor).run(
            cycle_id=cycle_id, now=ref, dry_run=dry_run
        )
        decisions.append(
            record_decision(
                db,
                cycle_id=cycle_id,
                agent="exit",
                action="ok",
                inputs={"positions": exit_result.get("positions_checked", 0), "dry_run": dry_run},
                output={
                    "positions_checked": exit_result.get("positions_checked", 0),
                    "decisions": exit_result.get("decisions", []),
                    "executions": exit_result.get("executions", []),
                },
                reason=(
                    f"Reviewed {exit_result.get('positions_checked', 0)} open position(s); "
                    f"{len(exit_result.get('executions', []))} exit action(s) submitted"
                ),
            )
        )
    except Exception as exc:  # noqa: BLE001 - review must still run
        exit_result = {"error": str(exc), "decisions": []}
        decisions.append(
            record_decision(
                db,
                cycle_id=cycle_id,
                agent="exit",
                action="failed",
                inputs={"dry_run": dry_run},
                output={"error_type": type(exc).__name__, "error": str(exc)},
                reason=f"Exit agent failed: {type(exc).__name__}: {exc}",
            )
        )

    try:
        review_result = await ReviewAgent(config, db, broker).run(now=ref)
        decisions.append(
            record_decision(
                db,
                cycle_id=cycle_id,
                agent="review",
                action="ok",
                inputs={},
                output={
                    "performance_summary": review_result.get("performance_summary", {}),
                    "readiness": {
                        "status": review_result.get("readiness", {}).get("status"),
                        "strategies": review_result.get("readiness", {}).get("strategies", {}),
                        "reasons": review_result.get("readiness", {}).get("reasons", []),
                    },
                },
                reason=f"Readiness status: {review_result.get('status', 'NO-GO')}",
            )
        )
    except Exception as exc:  # noqa: BLE001 - terminal agent
        review_result = {"error": str(exc)}
        decisions.append(
            record_decision(
                db,
                cycle_id=cycle_id,
                agent="review",
                action="failed",
                inputs={},
                output={"error_type": type(exc).__name__, "error": str(exc)},
                reason=f"Review agent failed: {type(exc).__name__}: {exc}",
            )
        )

    return to_jsonable(
        {
            "cycle_id": cycle_id,
            "dry_run": dry_run,
            "buys_stopped": buys_stopped,
            "strategy": strategy,
            "paper_settlement": paper_settlement,
            "decisions": decisions,
            "scout": {
                "scanned_limited": getattr(scout_result, "scanned_limited", 0),
                "listings": len(getattr(scout_result, "listings", [])),
            },
            "evidence": {
                "groups": len(getattr(evidence_result, "evidence", {})),
                "requests_used": getattr(evidence_result, "requests_used", 0),
            },
            "valuation": {
                "evaluated": valuation_result.get("evaluated", 0),
                "passed": valuation_result.get("passed", 0),
            },
            "risk": {
                "approved": len(risk_result.get("approved_intents", [])) if risk_result else 0,
                "blocked": risk_result.get("blocked", 0) if risk_result else 0,
            },
            "execution": {
                "executed": execution_result.get("executed_count", 0) if execution_result else 0,
                "results": execution_result.get("results", []) if execution_result else [],
            },
            "exit": exit_result,
            "review": review_result,
        }
    )
