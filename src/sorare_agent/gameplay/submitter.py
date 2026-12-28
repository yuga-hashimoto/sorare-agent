"""So5 lineup submission adapter with strict 3-mode guardrails and Pre-Set fallback."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from sorare_agent.api.graphql_client import SorareAPIError, SorareGraphQLClient
from sorare_agent.api.queries import (
    CONFIRM_SO5_LINEUPS_MUTATION,
    CREATE_OR_UPDATE_SO5_LINEUP_MUTATION,
)
from sorare_agent.config import AgentConfig
from sorare_agent.models import OptimizedLineup
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.safety.guardrails import HardGuardrails


def format_preset_fallback_markdown(lineups: list[OptimizedLineup]) -> str:
    """Render copy-friendly Markdown lineup instructions for manual / Pre-Set Lineups fallback."""
    lines = ["# Gameweek Lineup Proposal (Copy-Friendly / Pre-Set Fallback)", ""]
    if not lineups:
        lines.append("No eligible 5-card lineups could be formed for upcoming competitions.")
        return "\n".join(lines)

    for lu in lineups:
        lines.append(f"## {lu.display_name} (`{lu.leaderboard_slug}`) — Expected: **{lu.expected_score:.1f} pts**")
        lines.append("")
        lines.append("| Slot | Player | Position | Captain | Expected Pts | Card Slug |")
        lines.append("| :--- | :--- | :--- | :---: | :---: | :--- |")
        for item in lu.card_breakdown:
            cap_mark = "★" if item.get("captain") else ""
            lines.append(
                f"| {item['slot']} | {item['player_name']} | {item['position']} | {cap_mark} | "
                f"{item['expected_score']} | `{item['card_slug']}` |"
            )
        lines.append("")
    return "\n".join(lines)


class LineupSubmitter:
    """Submits So5 lineups via verified GraphQL mutations or safely falls back to Markdown instructions."""

    def __init__(
        self,
        config: AgentConfig,
        guardrails: HardGuardrails,
        audit: AuditLogger,
        client: SorareGraphQLClient | None = None,
    ) -> None:
        self.config = config
        self.guardrails = guardrails
        self.audit = audit
        self.client = client

    async def submit_lineups(
        self,
        lineups: list[OptimizedLineup],
        *,
        human_approved: bool = False,
        confirm_immediately: bool = False,
    ) -> dict[str, Any]:
        fallback_md = format_preset_fallback_markdown(lineups)
        decision = self.guardrails.evaluate_live_lineup_submit(human_approved=human_approved, actor="lineup_submitter")

        if not decision.allowed or self.client is None:
            return {
                "submitted": False,
                "fallback": True,
                "mode": self.config.mode.value,
                "reasons": decision.reasons if not decision.allowed else ["No authenticated GraphQL exec client configured"],
                "fallback_markdown": fallback_md,
            }

        submitted_ids: list[str] = []
        errors: list[str] = []

        for lu in lineups:
            appearances = [
                {
                    "cardSlug": slug,
                    "captain": slug == lu.captain_slug,
                    "boost": False,
                    "index": idx,
                }
                for idx, slug in enumerate(lu.card_slugs)
            ]
            variables = {
                "input": {
                    "so5LeaderboardId": lu.leaderboard_id,
                    "name": f"agent-{lu.leaderboard_slug}",
                    "draft": not confirm_immediately,
                    "so5Appearances": appearances,
                    "clientMutationId": uuid4().hex,
                }
            }
            try:
                data = await self.client.execute(CREATE_OR_UPDATE_SO5_LINEUP_MUTATION, variables)
                payload = data.get("createOrUpdateSo5Lineup") or {}
                mut_errors = payload.get("errors") or []
                if mut_errors:
                    errors.append(f"{lu.leaderboard_slug}: {mut_errors}")
                    continue
                so5_lu = payload.get("so5Lineup") or {}
                if so5_lu.get("id"):
                    submitted_ids.append(str(so5_lu["id"]))
            except SorareAPIError as exc:
                errors.append(f"{lu.leaderboard_slug}: {exc}")

        if confirm_immediately and submitted_ids:
            try:
                await self.client.execute(
                    CONFIRM_SO5_LINEUPS_MUTATION,
                    {"input": {"so5LineupIds": submitted_ids, "clientMutationId": uuid4().hex}},
                )
            except SorareAPIError as exc:
                errors.append(f"confirmSo5Lineups: {exc}")

        self.audit.log(
            "so5_lineup_submit",
            self.config.mode.value,
            "lineup_submitter",
            "submitted" if submitted_ids and not errors else "partial_or_fallback",
            {"submitted_ids": submitted_ids, "errors": errors},
        )
        return {
            "submitted": bool(submitted_ids) and not errors,
            "submitted_ids": submitted_ids,
            "errors": errors,
            "fallback": bool(errors),
            "fallback_markdown": fallback_md,
        }
