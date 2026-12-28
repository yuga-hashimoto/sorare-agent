"""Realistic MODE=paper simulator: maker bids, observable-sale exits, forced exits, P&L, drawdown."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sorare_agent.config import AgentConfig, ExecutionMode
from sorare_agent.models import (
    MAKER_FILL_DEAL_TYPE,
    SECONDARY_DEAL_TYPE,
    SaleRecord,
    TradeAction,
    TradeIntent,
    is_maker_intent,
    utc_now,
)
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.safety.guardrails import HardGuardrails
from sorare_agent.storage.db import Database


def _parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class PaperBroker:
    """Tracks virtual orders, listings, maker bids and positions against observed market evidence."""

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

    # --- entry paths ---

    def submit_paper_buy(
        self,
        intent: TradeIntent,
        *,
        target_exit_eur: float | None = None,
        slippage_bps: int = 100,
        auction_won: bool = True,
    ) -> dict[str, Any]:
        """Record a virtual taker buy/bid after passing deterministic guardrails."""
        if is_maker_intent(intent):
            return self.place_maker_bid(intent, target_exit_eur=target_exit_eur)
        decision = self.guardrails.evaluate_trade(intent, is_live_send=False, actor="paper_broker")
        if not decision.allowed:
            self.db.save_trade_intent(intent, status="blocked", mode=ExecutionMode.PAPER.value)
            return {"executed": False, "status": "blocked", "reasons": decision.reasons}

        order_id = f"paper-ord-{uuid4().hex[:10]}"
        now = utc_now()
        now_iso = now.isoformat()

        # Simulate realistic non-fill risk on auctions (e.g., outbid by another manager)
        if intent.action == TradeAction.BID_AUCTION and not auction_won:
            self.db.save_trade_intent(intent, status="unfilled_paper", mode=ExecutionMode.PAPER.value)
            with self.db.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO orders (
                        order_id, intent_id, mode, action, card_slug, player_slug, club_slug, league_slug,
                        rarity, price_eur, fee_eur, slippage_eur, status, created_at, settled_at, in_season, strategy
                    ) VALUES (?, ?, 'paper', ?, ?, ?, ?, ?, ?, ?, 0.0, 0.0, 'unfilled', ?, ?, ?, ?)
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
                        now_iso,
                        now_iso,
                        None if intent.in_season is None else int(bool(intent.in_season)),
                        intent.strategy,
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
        sellable_after = self._resolve_sellable_after(intent, now)

        self.db.save_trade_intent(intent, status="executed_paper", mode=ExecutionMode.PAPER.value)
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO orders (
                    order_id, intent_id, mode, action, card_slug, player_slug, club_slug, league_slug,
                    rarity, price_eur, fee_eur, slippage_eur, status, created_at, settled_at, in_season,
                    position_id, strategy
                ) VALUES (?, ?, 'paper', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'filled', ?, ?, ?, ?, ?)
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
                    now_iso,
                    now_iso,
                    None if intent.in_season is None else int(bool(intent.in_season)),
                    position_id,
                    intent.strategy,
                ),
            )
            conn.execute(
                """
                INSERT INTO positions (
                    position_id, mode, strategy, asset_id, card_slug, player_slug, club_slug, league_slug, rarity,
                    entry_price_eur, entry_fee_eur, target_exit_eur, current_floor_eur, status,
                    opened_at, in_season, order_id, sellable_after, bought_with_discount_credits
                ) VALUES (?, 'paper', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?)
                """,
                (
                    position_id,
                    intent.strategy,
                    intent.asset_id,
                    intent.card_slug,
                    intent.player_slug,
                    intent.club_slug,
                    intent.league_slug,
                    intent.rarity.value,
                    effective_entry,
                    entry_fx_fee_eur,
                    exit_target,
                    intent.market_floor_eur,
                    now_iso,
                    None if intent.in_season is None else int(bool(intent.in_season)),
                    order_id,
                    sellable_after.isoformat() if sellable_after is not None else None,
                    int(intent.bought_with_discount_credits),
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

    def _resolve_sellable_after(self, intent: TradeIntent, now: datetime) -> datetime | None:
        if intent.sellable_after is not None:
            return _aware(intent.sellable_after)
        if intent.bought_with_discount_credits:
            return _aware(now) + timedelta(days=self.config.discount_credit_lock_days)
        return None

    def place_maker_bid(
        self,
        intent: TradeIntent,
        *,
        target_exit_eur: float | None = None,
    ) -> dict[str, Any]:
        """Register a paper-only passive bid; reserves paper budget while open."""
        decision = self.guardrails.evaluate_trade(intent, is_live_send=False, actor="paper_broker")
        if not decision.allowed:
            self.db.save_trade_intent(intent, status="blocked", mode=ExecutionMode.PAPER.value)
            return {"executed": False, "status": "blocked", "reasons": decision.reasons}

        now = utc_now()
        now_iso = now.isoformat()
        expires_at = now + timedelta(hours=self.config.maker_bid_ttl_hours)
        order_id = f"paper-bid-{uuid4().hex[:10]}"
        exit_target = round(
            target_exit_eur
            if target_exit_eur is not None
            else max(intent.market_median_eur, intent.price_eur * 1.18),
            4,
        )
        self.db.save_trade_intent(intent, status="open_paper", mode=ExecutionMode.PAPER.value)
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO orders (
                    order_id, intent_id, mode, action, card_slug, player_slug, club_slug, league_slug,
                    rarity, price_eur, fee_eur, slippage_eur, status, created_at, in_season, strategy
                ) VALUES (?, ?, 'paper', ?, ?, ?, ?, ?, ?, ?, 0.0, 0.0, 'open', ?, ?, ?)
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
                    now_iso,
                    None if intent.in_season is None else int(bool(intent.in_season)),
                    "maker",
                ),
            )
            conn.execute(
                """
                INSERT INTO paper_maker_orders (
                    order_id, intent_id, asset_id, card_slug, player_slug, club_slug, league_slug, rarity,
                    in_season, bid_price_eur, target_exit_eur, status, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)
                """,
                (
                    order_id,
                    intent.intent_id,
                    intent.asset_id,
                    intent.card_slug,
                    intent.player_slug,
                    intent.club_slug,
                    intent.league_slug,
                    intent.rarity.value,
                    None if intent.in_season is None else int(bool(intent.in_season)),
                    intent.price_eur,
                    exit_target,
                    now_iso,
                    expires_at.isoformat(),
                ),
            )
        self.audit.log(
            "paper_maker_bid_opened",
            "paper",
            "paper_broker",
            "open",
            {
                "order_id": order_id,
                "bid_price_eur": intent.price_eur,
                "target_exit_eur": exit_target,
                "expires_at": expires_at.isoformat(),
            },
        )
        return {
            "executed": True,
            "status": "open",
            "order_id": order_id,
            "expires_at": expires_at.isoformat(),
            "target_exit_eur": exit_target,
        }

    def submit_paper_listing(self, intent: TradeIntent) -> dict[str, Any]:
        """Create or reprice the single active paper listing for a position (no duplicates)."""
        decision = self.guardrails.evaluate_trade(intent, is_live_send=False, actor="paper_broker")
        if not decision.allowed:
            self.db.save_trade_intent(intent, status="blocked", mode=ExecutionMode.PAPER.value)
            return {"executed": False, "status": "blocked", "reasons": decision.reasons}

        position_id = intent.position_id
        if position_id is None:
            with self.db.connect() as conn:
                row = conn.execute(
                    """
                    SELECT position_id FROM positions
                    WHERE mode = 'paper' AND status = 'open' AND card_slug = ?
                    ORDER BY opened_at DESC LIMIT 1
                    """,
                    (intent.card_slug,),
                ).fetchone()
            if row is not None:
                position_id = str(row["position_id"])
        if position_id is None:
            self.db.save_trade_intent(intent, status="blocked", mode=ExecutionMode.PAPER.value)
            return {
                "executed": False,
                "status": "blocked",
                "reasons": ["No matching open paper position for LIST_FOR_SALE"],
            }
        now_iso = utc_now().isoformat()
        self.db.save_trade_intent(intent, status="executed_paper", mode=ExecutionMode.PAPER.value)
        with self.db.connect() as conn:
            existing = conn.execute(
                "SELECT * FROM paper_listings WHERE position_id = ? AND status = 'active' LIMIT 1",
                (position_id,),
            ).fetchone()
            if existing is not None:
                listing_id = str(existing["listing_id"])
                conn.execute(
                    """
                    UPDATE paper_listings
                    SET list_price_eur = ?, target_exit_eur = ?, listed_at = ?, updated_at = ?
                    WHERE listing_id = ?
                    """,
                    (
                        intent.price_eur,
                        intent.market_median_eur,
                        now_iso,
                        now_iso,
                        listing_id,
                    ),
                )
                status = "relisted"
            else:
                listing_id = f"paper-list-{uuid4().hex[:10]}"
                conn.execute(
                    """
                    INSERT INTO paper_listings (
                        listing_id, position_id, card_slug, player_slug, rarity, in_season,
                        list_price_eur, target_exit_eur, status, created_at, listed_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
                    """,
                    (
                        listing_id,
                        position_id,
                        intent.card_slug,
                        intent.player_slug,
                        intent.rarity.value,
                        None if intent.in_season is None else int(bool(intent.in_season)),
                        intent.price_eur,
                        intent.market_median_eur,
                        now_iso,
                        now_iso,
                        now_iso,
                    ),
                )
                status = "listed"
                conn.execute(
                    """
                    INSERT INTO orders (
                        order_id, intent_id, mode, action, card_slug, player_slug, club_slug, league_slug,
                        rarity, price_eur, fee_eur, slippage_eur, status, created_at, in_season, strategy
                    ) VALUES (?, ?, 'paper', ?, ?, ?, ?, ?, ?, ?, 0.0, 0.0, 'open', ?, ?, ?)
                    """,
                    (
                        f"paper-list-ord-{uuid4().hex[:8]}",
                        intent.intent_id,
                        intent.action.value,
                        intent.card_slug,
                        intent.player_slug,
                        intent.club_slug,
                        intent.league_slug,
                        intent.rarity.value,
                        intent.price_eur,
                        now_iso,
                        None if intent.in_season is None else int(bool(intent.in_season)),
                        intent.strategy,
                    ),
                )
            if existing is not None:
                conn.execute(
                    """
                    UPDATE orders SET price_eur = ?
                    WHERE rowid = (
                        SELECT rowid FROM orders
                        WHERE mode = 'paper' AND action = 'LIST_FOR_SALE'
                          AND card_slug = ? AND status = 'open'
                        ORDER BY created_at DESC, rowid DESC LIMIT 1
                    )
                    """,
                    (intent.price_eur, intent.card_slug),
                )
        self.audit.log(
            "paper_listing_set",
            "paper",
            "paper_broker",
            status,
            {
                "listing_id": listing_id,
                "position_id": position_id,
                "list_price_eur": intent.price_eur,
            },
        )
        return {
            "executed": True,
            "status": status,
            "listing_id": listing_id,
            "position_id": position_id,
            "list_price_eur": intent.price_eur,
        }

    # --- settlement / matching ---

    def mark_and_settle(
        self,
        floor_by_player: Mapping[Any, float],
        *,
        as_of: datetime | None = None,
        exit_bid_discount: float | None = None,
        sales: Sequence[SaleRecord] | None = None,
    ) -> list[dict[str, Any]]:
        """Fill target exits on observed sales, fill/expire maker bids, force stop/aging exits."""
        now = _aware(as_of or utc_now())
        discount = self.config.exit_bid_discount if exit_bid_discount is None else exit_bid_discount
        closed_events: list[dict[str, Any]] = []

        # 1) Update floors for open paper positions.
        open_positions = self.db.get_open_positions(ExecutionMode.PAPER.value)
        for pos in open_positions:
            new_floor = self._resolve_floor(pos, floor_by_player)
            if new_floor is not None and abs(new_floor - float(pos["current_floor_eur"])) > 1e-9:
                with self.db.connect() as conn:
                    conn.execute(
                        "UPDATE positions SET current_floor_eur = ? WHERE position_id = ?",
                        (new_floor, pos["position_id"]),
                    )

        # 2) Maker bids: fill from observations dated <= expires_at before expiring overdue bids.
        all_sales = list(sales) if sales is not None else None
        self._settle_maker_orders(now, all_sales)

        # 3/4) Target sale fills and max-holding forced exits in chronological order.
        closed_events.extend(self._settle_listings_and_forced_exits(now, all_sales, discount))
        return closed_events

    def _resolve_floor(self, pos: Mapping[str, Any], floor_by_player: Mapping[Any, float]) -> float | None:
        player_slug = pos["player_slug"]
        season_flag = pos.get("in_season") if isinstance(pos, Mapping) else None
        rarity_value = str(pos["rarity"])
        if season_flag is not None:
            composite = (player_slug, rarity_value, bool(season_flag))
            season_key = (player_slug, bool(season_flag))
            if composite in floor_by_player:
                return float(floor_by_player[composite])
            if season_key in floor_by_player:
                return float(floor_by_player[season_key])
        if player_slug in floor_by_player:
            return float(floor_by_player[player_slug])
        return None

    def _settle_maker_orders(
        self, now: datetime, sales: Sequence[SaleRecord] | None
    ) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            orders = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM paper_maker_orders WHERE status = 'open' ORDER BY created_at ASC"
                ).fetchall()
            ]
        if not orders:
            return []
        now_iso = now.isoformat()
        buy_sales = (
            [s for s in sales if s.deal_type == MAKER_FILL_DEAL_TYPE]
            if sales is not None
            else self.db.get_sales_for_fill(deal_types=(MAKER_FILL_DEAL_TYPE,), until=now)
        )
        buy_sales.sort(key=lambda s: (s.sold_at, s.sale_id))
        events: list[dict[str, Any]] = []
        for order in orders:
            expires_at = _parse_iso(str(order["expires_at"]))
            created_at = _parse_iso(str(order["created_at"]))
            filled = False
            for sale in buy_sales:
                sold_at = _aware(sale.sold_at)
                if sold_at <= created_at or sold_at > expires_at:
                    continue
                if (
                    sale.player_slug != order["player_slug"]
                    or sale.rarity.value != order["rarity"]
                    or sale.in_season is None
                    or int(bool(sale.in_season)) != int(order["in_season"] or 0)
                ):
                    continue
                if sale.price_eur > float(order["bid_price_eur"]) + 1e-9:
                    continue
                if not self._claim_sale(sale.sale_id, match_type="maker_fill", ref_id=str(order["order_id"]), now=now):
                    continue
                pos_id = self._fill_maker_order(order, sale, now)
                events.append(
                    {
                        "order_id": order["order_id"],
                        "position_id": pos_id,
                        "reason": "maker_bid_filled",
                        "matched_sale_id": sale.sale_id,
                    }
                )
                filled = True
                break
            if filled:
                continue
            if expires_at <= now:
                with self.db.connect() as conn:
                    conn.execute(
                        "UPDATE paper_maker_orders SET status = 'expired' WHERE order_id = ?",
                        (order["order_id"],),
                    )
                    conn.execute(
                        "UPDATE orders SET status = 'cancelled', settled_at = ? WHERE order_id = ?",
                        (now_iso, order["order_id"]),
                    )
                self.audit.log(
                    "paper_maker_bid_expired",
                    "paper",
                    "paper_broker",
                    "expired",
                    {"order_id": order["order_id"]},
                )
                events.append({"order_id": order["order_id"], "reason": "maker_bid_expired"})
        return events

    def _claim_sale(self, sale_id: str, *, match_type: str, ref_id: str, now: datetime) -> bool:
        with self.db.connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO paper_matched_sales (sale_id, match_type, ref_id, matched_at)
                VALUES (?, ?, ?, ?)
                """,
                (sale_id, match_type, ref_id, now.isoformat()),
            )
            return cur.rowcount == 1

    def _fill_maker_order(self, order: Mapping[str, Any], sale: SaleRecord, now: datetime) -> str:
        position_id = f"paper-pos-{uuid4().hex[:10]}"
        now_iso = now.isoformat()
        bid_price = float(order["bid_price_eur"])
        entry_fee = round(bid_price * (self.config.fx_spread_bps / 10_000.0), 4)
        fill_at = _aware(sale.sold_at)
        with self.db.connect() as conn:
            conn.execute(
                """
                UPDATE paper_maker_orders
                SET status = 'filled', filled_at = ?, matched_sale_id = ?, position_id = ?
                WHERE order_id = ?
                """,
                (fill_at.isoformat(), sale.sale_id, position_id, order["order_id"]),
            )
            conn.execute(
                """
                UPDATE orders
                SET status = 'filled', position_id = ?, settled_at = ?
                WHERE order_id = ?
                """,
                (position_id, now_iso, order["order_id"]),
            )
            conn.execute(
                """
                INSERT INTO positions (
                    position_id, mode, strategy, asset_id, card_slug, player_slug, club_slug, league_slug, rarity,
                    entry_price_eur, entry_fee_eur, target_exit_eur, current_floor_eur, status,
                    opened_at, in_season, order_id, sellable_after, bought_with_discount_credits
                ) VALUES (?, 'paper', 'maker', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, NULL, 0)
                """,
                (
                    position_id,
                    str(order.get("asset_id") or ""),
                    order["card_slug"],
                    order["player_slug"],
                    order["club_slug"],
                    order["league_slug"],
                    order["rarity"],
                    bid_price,
                    entry_fee,
                    float(order["target_exit_eur"]),
                    bid_price,
                    fill_at.isoformat(),
                    order["in_season"],
                    order["order_id"],
                ),
            )
        self.audit.log(
            "paper_maker_bid_filled",
            "paper",
            "paper_broker",
            "filled",
            {
                "order_id": order["order_id"],
                "position_id": position_id,
                "matched_sale_id": sale.sale_id,
                "entry_price_eur": bid_price,
            },
        )
        return position_id

    def _settle_listings_and_forced_exits(
        self,
        now: datetime,
        sales: Sequence[SaleRecord] | None,
        discount: float,
    ) -> list[dict[str, Any]]:
        sale_events = (
            [s for s in sales if s.deal_type == SECONDARY_DEAL_TYPE]
            if sales is not None
            else self.db.get_sales_for_fill(deal_types=(SECONDARY_DEAL_TYPE,), until=now)
        )
        sale_events = sorted(
            [s for s in sale_events if _aware(s.sold_at) <= now],
            key=lambda s: (s.sold_at, s.sale_id),
        )
        open_positions = self.db.get_open_positions(ExecutionMode.PAPER.value)
        if not open_positions:
            return []
        deadlines: list[tuple[datetime, str]] = []
        for pos in open_positions:
            opened_at = _parse_iso(str(pos["opened_at"]))
            deadline = opened_at + timedelta(days=self.config.max_holding_days)
            if deadline <= now:
                deadlines.append((deadline, str(pos["position_id"])))
        timeline: list[tuple[datetime, int, Any]] = []
        for deadline, pid in deadlines:
            timeline.append((deadline, 0, pid))
        for sale in sale_events:
            timeline.append((_aware(sale.sold_at), 1, sale))
        timeline.sort(key=lambda item: (item[0], item[1]))
        closed: list[dict[str, Any]] = []

        for when, kind, payload in timeline:
            if kind == 0:
                pid = str(payload)
                with self.db.connect() as conn:
                    row = conn.execute(
                        "SELECT * FROM positions WHERE position_id = ? AND status = 'open'",
                        (pid,),
                    ).fetchone()
                if row is None:
                    continue
                pos = dict(row)
                floor = float(pos["current_floor_eur"])
                event = self._close_position(
                    pos,
                    exit_price=round(floor * (1.0 - discount), 4),
                    reason="max_holding_period_exit",
                    now=when,
                    listing_status="cancelled",
                )
                closed.append(event)
                continue

            sale = payload
            with self.db.connect() as conn:
                rows = conn.execute(
                    """
                    SELECT l.*, p.entry_price_eur, p.entry_fee_eur, p.card_slug AS pos_card_slug,
                           p.player_slug AS pos_player_slug, p.status AS pos_status
                    FROM paper_listings l
                    JOIN positions p ON p.position_id = l.position_id
                    WHERE l.status = 'active' AND p.status = 'open' AND p.mode = 'paper'
                    ORDER BY l.listed_at ASC, l.listing_id ASC
                    """
                ).fetchall()
            for raw_listing in rows:
                listing = dict(raw_listing)
                listed_at = _parse_iso(str(listing["listed_at"]))
                if when <= listed_at:
                    continue
                if (
                    sale.player_slug != listing["player_slug"]
                    or sale.rarity.value != listing["rarity"]
                    or sale.in_season is None
                    or listing["in_season"] is None
                    or int(bool(sale.in_season)) != int(listing["in_season"])
                ):
                    continue
                if sale.price_eur + 1e-9 < float(listing["list_price_eur"]):
                    continue
                if not self._claim_sale(
                    sale.sale_id, match_type="exit_fill", ref_id=str(listing["listing_id"]), now=now
                ):
                    continue
                pos = {
                    "position_id": listing["position_id"],
                    "card_slug": listing["pos_card_slug"],
                    "player_slug": listing["pos_player_slug"],
                    "entry_price_eur": listing["entry_price_eur"],
                    "entry_fee_eur": listing["entry_fee_eur"],
                    "current_floor_eur": float(listing["list_price_eur"]),
                }
                event = self._close_position(
                    pos,
                    exit_price=float(listing["list_price_eur"]),
                    reason="take_profit_observed_sale",
                    now=when,
                    listing_status="filled",
                    exit_sale_id=sale.sale_id,
                )
                closed.append(event)
                break

        # Stop-loss forced exits at settlement time for positions still open.
        for pos in self.db.get_open_positions(ExecutionMode.PAPER.value):
            floor = float(pos["current_floor_eur"])
            stop_level = float(pos["entry_price_eur"]) * (1.0 - self.config.stop_loss_floor_drop_pct)
            if floor <= stop_level:
                event = self._close_position(
                    pos,
                    exit_price=round(floor * (1.0 - discount), 4),
                    reason="stop_loss_floor_drop",
                    now=now,
                    listing_status="cancelled",
                )
                closed.append(event)
        return closed

    def _close_position(
        self,
        pos: Mapping[str, Any],
        *,
        exit_price: float,
        reason: str,
        now: datetime,
        listing_status: str,
        exit_sale_id: str | None = None,
    ) -> dict[str, Any]:
        now_iso = now.isoformat()
        exit_fee = round(exit_price * (self.config.market_fee_bps / 10_000.0), 4)
        total_cost = float(pos["entry_price_eur"]) + float(pos["entry_fee_eur"])
        realized_pnl = round((exit_price - exit_fee) - total_cost, 4)
        with self.db.connect() as conn:
            conn.execute(
                """
                UPDATE positions
                SET current_floor_eur = ?, status = 'closed', closed_at = ?,
                    exit_price_eur = ?, exit_fee_eur = ?, realized_pnl_eur = ?
                WHERE position_id = ? AND status = 'open'
                """,
                (exit_price, now_iso, exit_price, exit_fee, realized_pnl, pos["position_id"]),
            )
            conn.execute(
                """
                UPDATE paper_listings
                SET status = ?, filled_at = ?, updated_at = ?, exit_sale_id = COALESCE(?, exit_sale_id)
                WHERE position_id = ? AND status = 'active'
                """,
                (listing_status, now_iso if listing_status == "filled" else None, now_iso, exit_sale_id, pos["position_id"]),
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
                (pos["position_id"], realized_pnl, new_cum, now_iso),
            )
        event = {
            "position_id": pos["position_id"],
            "card_slug": pos["card_slug"],
            "reason": reason,
            "exit_price_eur": exit_price,
            "exit_fee_eur": exit_fee,
            "realized_pnl_eur": realized_pnl,
        }
        if exit_sale_id:
            event["exit_sale_id"] = exit_sale_id
        self.audit.log("paper_position_closed", "paper", "paper_broker", reason, event)
        return event

    # --- reporting ---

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
        profit_factor = (
            round(gross_profit / gross_loss, 3) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)
        )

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
