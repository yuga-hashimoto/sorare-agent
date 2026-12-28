"""Exit agent: produces LIST_FOR_SALE decisions/intents for every open position."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from sorare_agent.config import AgentConfig
from sorare_agent.models import Rarity, TradeAction, TradeIntent, utc_now
from sorare_agent.storage.db import Database
from sorare_agent.trading.exit import plan_exit


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class ExitAgent:
    name = "exit"

    def __init__(self, config: AgentConfig, db: Database, executor: Any) -> None:
        self.config = config
        self.db = db
        self.executor = executor

    async def run(
        self,
        *,
        cycle_id: str = "",
        now: datetime | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        ref = _aware(now or utc_now())
        positions = self.db.get_open_positions(self.config.mode.value)
        decisions: list[dict[str, Any]] = []
        executions: list[dict[str, Any]] = []
        for pos in positions:
            rarity = Rarity(str(pos.get("rarity") or self.config.rarity))
            raw_season = pos.get("in_season")
            in_season = bool(raw_season) if raw_season is not None else True
            sales = self.db.get_recent_sales(
                str(pos["player_slug"]), rarity, in_season, days=30
            )
            floor = self.db.get_latest_floor(str(pos["player_slug"]), rarity, in_season)
            if floor is None:
                floor = float(pos.get("current_floor_eur") or 0.0)
            plan = plan_exit(pos, config=self.config, recent_sales=sales, floor_eur=floor, now=ref)
            decision: dict[str, Any] = {
                "position_id": plan.position_id,
                "card_slug": plan.card_slug,
                "player_slug": plan.player_slug,
                "action": plan.action,
                "should_list": plan.should_list,
                "target_price_eur": plan.target_price_eur,
                "median_sale_eur": plan.median_sale_eur,
                "floor_price_eur": plan.floor_price_eur,
                "reason": plan.reason,
                "already_listed": False,
                "intent_id": None,
                "execution": None,
            }
            if not plan.should_list:
                decisions.append(decision)
                continue

            if self.config.mode.value == "paper":
                with self.db.connect() as conn:
                    active = conn.execute(
                        """
                        SELECT * FROM paper_listings
                        WHERE position_id = ? AND status = 'active' LIMIT 1
                        """,
                        (plan.position_id,),
                    ).fetchone()
                if active is not None and abs(float(active["list_price_eur"]) - plan.target_price_eur) < 1e-6:
                    decision["already_listed"] = True
                    decision["reason"] = f"Already listed at €{plan.target_price_eur:.2f}; no duplicate listing"
                    decisions.append(decision)
                    continue
            else:
                pending = self._existing_pending_listing(plan.card_slug, plan.position_id)
                if pending is not None:
                    decision["already_listed"] = True
                    decision["intent_id"] = pending
                    decision["reason"] = "Active/pending LIST_FOR_SALE intent already exists; no duplicate listing"
                    decisions.append(decision)
                    continue

            if dry_run:
                decision["execution"] = {"executed": False, "status": "dry_run"}
                decisions.append(decision)
                continue

            pos_strategy: Literal["taker", "maker"] = (
                "maker" if str(pos.get("strategy")) == "maker" else "taker"
            )
            intent = TradeIntent(
                action=TradeAction.LIST_FOR_SALE,
                strategy=pos_strategy,
                card_slug=plan.card_slug,
                asset_id=str(pos.get("asset_id") or ""),
                player_slug=plan.player_slug,
                club_slug=str(pos.get("club_slug") or "unknown"),
                league_slug=str(pos.get("league_slug") or "unknown"),
                rarity=rarity,
                price_eur=plan.target_price_eur,
                in_season=in_season,
                market_median_eur=max(0.01, plan.median_sale_eur),
                market_floor_eur=max(0.01, plan.floor_price_eur),
                position_id=plan.position_id,
                reason=plan.reason,
            )
            execution = await self.executor.process_intent(intent, actor="agent:exit")
            decision["intent_id"] = intent.intent_id
            decision["execution"] = execution
            executions.append(execution)
            decisions.append(decision)

        return {
            "cycle_id": cycle_id,
            "positions_checked": len(positions),
            "decisions": decisions,
            "executions": executions,
        }

    def _existing_pending_listing(self, card_slug: str, position_id: str) -> str | None:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT intent_id, payload_json FROM trade_intents
                WHERE action = 'LIST_FOR_SALE' AND status IN ('pending_approval', 'executing')
                ORDER BY created_at DESC
                """
            ).fetchall()
            for row in rows:
                payload = str(row["payload_json"] or "")
                if f'"card_slug":"{card_slug}"' in payload or f'"position_id":"{position_id}"' in payload:
                    return str(row["intent_id"])
            order = conn.execute(
                """
                SELECT order_id FROM orders
                WHERE action = 'LIST_FOR_SALE'
                  AND status IN ('submitting', 'unknown', 'open')
                  AND card_slug = ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (card_slug,),
            ).fetchone()
            if order is not None:
                return str(order["order_id"])
            return None
