"""SQLite WAL storage repository for market state, paper/live ledgers, and audit logs."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from sorare_agent.models import (
    MarketListing,
    NewsSignal,
    OwnedCard,
    Position,
    Rarity,
    SaleRecord,
    SupportedCurrency,
    TradeIntent,
    utc_now,
)
from sorare_agent.secrets import redact_secrets

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


class Database:
    """Thread-safe SQLite repository with WAL mode and schema auto-migration."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        ddl = SCHEMA_PATH.read_text(encoding="utf-8")
        with self.connect() as conn:
            conn.executescript(ddl)
            conn.execute(
                """
                INSERT OR IGNORE INTO circuit_breaker_state (id, tripped, reason, consecutive_api_errors, updated_at)
                VALUES (1, 0, '', 0, ?)
                """,
                (utc_now().isoformat(),),
            )

    # --- Market snapshots & sales ---

    def record_listing(self, listing: MarketListing) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO card_snapshots (
                    card_slug, asset_id, player_slug, rarity, club_slug, league_slug,
                    ask_price_eur, floor_price_eur, listing_id, listing_type, currency, observed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    listing.card_slug,
                    listing.asset_id,
                    listing.player_slug,
                    listing.rarity.value,
                    listing.club_slug,
                    listing.league_slug,
                    listing.ask_price_eur,
                    listing.floor_price_eur,
                    listing.listing_id,
                    listing.listing_type,
                    listing.currency.value,
                    listing.observed_at.isoformat(),
                ),
            )

    def record_sale(self, sale: SaleRecord) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO market_sales (
                    sale_id, player_slug, card_slug, rarity, price_eur, currency, deal_type, sold_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sale.sale_id,
                    sale.player_slug,
                    sale.card_slug,
                    sale.rarity.value,
                    sale.price_eur,
                    sale.currency.value,
                    sale.deal_type,
                    sale.sold_at.isoformat(),
                ),
            )

    def get_recent_sales(self, player_slug: str, rarity: Rarity, days: int = 30) -> list[SaleRecord]:
        cutoff = (utc_now() - timedelta(days=days)).isoformat()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM market_sales
                WHERE player_slug = ? AND rarity = ? AND sold_at >= ?
                ORDER BY sold_at DESC
                """,
                (player_slug, rarity.value, cutoff),
            ).fetchall()
        return [
            SaleRecord(
                sale_id=r["sale_id"],
                player_slug=r["player_slug"],
                card_slug=r["card_slug"],
                rarity=Rarity(r["rarity"]),
                price_eur=r["price_eur"],
                currency=SupportedCurrency(r["currency"]),
                deal_type=r["deal_type"],
                sold_at=datetime.fromisoformat(r["sold_at"]),
            )
            for r in rows
        ]

    def get_latest_floor(self, player_slug: str, rarity: Rarity) -> float | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT floor_price_eur FROM card_snapshots
                WHERE player_slug = ? AND rarity = ?
                ORDER BY observed_at DESC LIMIT 1
                """,
                (player_slug, rarity.value),
            ).fetchone()
        return float(row["floor_price_eur"]) if row else None

    # --- Owned cards ---

    def upsert_owned_card(self, card: OwnedCard) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO owned_cards (
                    card_slug, asset_id, player_slug, player_name, position, rarity,
                    club_slug, league_slug, age, season_year, in_season, bonus_pct,
                    l5_avg, l15_avg, projected_score, is_injured, is_suspended,
                    has_fixture, cost_basis_eur, acquired_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(card_slug) DO UPDATE SET
                    asset_id=excluded.asset_id,
                    bonus_pct=excluded.bonus_pct,
                    l5_avg=excluded.l5_avg,
                    l15_avg=excluded.l15_avg,
                    projected_score=excluded.projected_score,
                    is_injured=excluded.is_injured,
                    is_suspended=excluded.is_suspended,
                    has_fixture=excluded.has_fixture,
                    cost_basis_eur=excluded.cost_basis_eur
                """,
                (
                    card.card_slug,
                    card.asset_id,
                    card.player_slug,
                    card.player_name,
                    card.position.value,
                    card.rarity.value,
                    card.club_slug,
                    card.league_slug,
                    card.age,
                    card.season_year,
                    int(card.in_season),
                    card.bonus_pct,
                    card.l5_avg,
                    card.l15_avg,
                    card.projected_score,
                    int(card.is_injured),
                    int(card.is_suspended),
                    int(card.has_fixture),
                    card.cost_basis_eur,
                    card.acquired_at.isoformat(),
                ),
            )

    def get_owned_cards(self, rarity: Rarity | None = None) -> list[OwnedCard]:
        with self.connect() as conn:
            if rarity:
                rows = conn.execute("SELECT * FROM owned_cards WHERE rarity = ?", (rarity.value,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM owned_cards").fetchall()
        return [
            OwnedCard(
                card_slug=r["card_slug"],
                asset_id=r["asset_id"],
                player_slug=r["player_slug"],
                player_name=r["player_name"],
                position=Position(r["position"]),
                rarity=Rarity(r["rarity"]),
                club_slug=r["club_slug"],
                league_slug=r["league_slug"],
                age=r["age"],
                season_year=r["season_year"],
                in_season=bool(r["in_season"]),
                bonus_pct=r["bonus_pct"],
                l5_avg=r["l5_avg"],
                l15_avg=r["l15_avg"],
                projected_score=r["projected_score"],
                is_injured=bool(r["is_injured"]),
                is_suspended=bool(r["is_suspended"]),
                has_fixture=bool(r["has_fixture"]),
                cost_basis_eur=r["cost_basis_eur"],
                acquired_at=datetime.fromisoformat(r["acquired_at"]),
            )
            for r in rows
        ]

    # --- News signals ---

    def record_news_signal(self, signal: NewsSignal) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO news_signals (
                    signal_id, player_slug, confidence, catalyst_type, horizon_days,
                    price_impact_pct, score_impact_pts, summary, source_url, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    signal.signal_id,
                    signal.player_slug,
                    signal.confidence,
                    signal.catalyst_type.value,
                    signal.horizon_days,
                    signal.price_impact_pct,
                    signal.score_impact_pts,
                    signal.summary,
                    signal.source_url,
                    signal.created_at.isoformat(),
                ),
            )

    def get_active_signals(self, player_slug: str, max_age_days: int = 14) -> list[NewsSignal]:
        cutoff = (utc_now() - timedelta(days=max_age_days)).isoformat()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM news_signals
                WHERE player_slug = ? AND created_at >= ?
                ORDER BY created_at DESC
                """,
                (player_slug, cutoff),
            ).fetchall()
        return [NewsSignal(**dict(r)) for r in rows]

    # --- Trade intents, orders, positions, daily metrics ---

    def save_trade_intent(self, intent: TradeIntent, status: str, mode: str) -> None:
        now = utc_now().isoformat()
        payload = redact_secrets(intent.model_dump_json())
        with self.connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO trade_intents (
                    intent_id, action, card_slug, player_slug, rarity, price_eur,
                    expected_profit_eur, expected_roi, status, mode, payload_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    intent.intent_id,
                    intent.action.value,
                    intent.card_slug,
                    intent.player_slug,
                    intent.rarity.value,
                    intent.price_eur,
                    intent.expected_profit_eur,
                    intent.expected_roi,
                    status,
                    mode,
                    payload,
                    intent.created_at.isoformat(),
                    now,
                ),
            )

    def update_intent_status(self, intent_id: str, status: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE trade_intents SET status = ?, updated_at = ? WHERE intent_id = ?",
                (status, utc_now().isoformat(), intent_id),
            )

    def get_trade_intent(self, intent_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM trade_intents WHERE intent_id = ?", (intent_id,)).fetchone()
        return dict(row) if row else None

    def get_daily_stats(self, mode: str, day_utc: datetime | None = None) -> dict[str, float | int]:
        ref = day_utc or utc_now()
        day_start = ref.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        with self.connect() as conn:
            orders_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS trade_count,
                    COALESCE(SUM(CASE WHEN action IN ('BUY_OFFER', 'BID_AUCTION') THEN price_eur ELSE 0 END), 0.0) AS spend_eur
                FROM orders
                WHERE mode = ? AND status IN ('filled', 'open', 'settled') AND created_at >= ?
                """,
                (mode, day_start),
            ).fetchone()

            realized_row = conn.execute(
                """
                SELECT COALESCE(SUM(realized_pnl_eur), 0.0) AS realized_pnl
                FROM positions
                WHERE mode = ? AND status = 'closed' AND closed_at >= ?
                """,
                (mode, day_start),
            ).fetchone()

            open_row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(entry_price_eur + entry_fee_eur), 0.0) AS deployed_eur,
                    COALESCE(SUM(current_floor_eur - (entry_price_eur + entry_fee_eur)), 0.0) AS unrealized_pnl
                FROM positions
                WHERE mode = ? AND status = 'open'
                """,
                (mode,),
            ).fetchone()

        realized_pnl = float(realized_row["realized_pnl"])
        unrealized_pnl = float(open_row["unrealized_pnl"])
        daily_net_pnl = realized_pnl + min(0.0, unrealized_pnl)
        daily_loss = max(0.0, -daily_net_pnl)

        return {
            "trade_count": int(orders_row["trade_count"]),
            "spend_eur": float(orders_row["spend_eur"]),
            "deployed_eur": float(open_row["deployed_eur"]),
            "realized_pnl_eur": realized_pnl,
            "unrealized_pnl_eur": unrealized_pnl,
            "daily_loss_eur": daily_loss,
        }

    def get_open_positions(self, mode: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM positions WHERE mode = ? AND status = 'open' ORDER BY opened_at ASC",
                (mode,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_closed_positions(self, mode: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM positions WHERE mode = ? AND status = 'closed' ORDER BY closed_at DESC",
                (mode,),
            ).fetchall()
        return [dict(r) for r in rows]

    # --- Circuit breaker ---

    def get_circuit_breaker(self) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM circuit_breaker_state WHERE id = 1").fetchone()
        return dict(row) if row else {"tripped": 0, "reason": "", "consecutive_api_errors": 0}

    def record_api_error(self, reason: str, threshold: int) -> dict[str, Any]:
        now = utc_now().isoformat()
        with self.connect() as conn:
            row = conn.execute("SELECT consecutive_api_errors, tripped FROM circuit_breaker_state WHERE id = 1").fetchone()
            count = int(row["consecutive_api_errors"]) + 1
            tripped = 1 if (count >= threshold or int(row["tripped"]) == 1) else 0
            conn.execute(
                """
                UPDATE circuit_breaker_state
                SET consecutive_api_errors = ?, tripped = ?, reason = ?, updated_at = ?
                WHERE id = 1
                """,
                (count, tripped, reason if tripped else "", now),
            )
        return self.get_circuit_breaker()

    def record_api_success(self) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE circuit_breaker_state SET consecutive_api_errors = 0, updated_at = ? WHERE id = 1",
                (utc_now().isoformat(),),
            )

    def trip_circuit_breaker(self, reason: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE circuit_breaker_state SET tripped = 1, reason = ?, updated_at = ? WHERE id = 1",
                (reason, utc_now().isoformat()),
            )

    def reset_circuit_breaker(self) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE circuit_breaker_state SET tripped = 0, reason = '', consecutive_api_errors = 0, updated_at = ? WHERE id = 1",
                (utc_now().isoformat(),),
            )

    # --- ActionCable deduplication ---

    def record_actioncable_event(
        self, event_hash: str, channel: str, event_type: str, card_slug: str | None, payload: dict[str, Any]
    ) -> bool:
        """Returns True if new event inserted, False if duplicate."""
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO actioncable_events (
                    event_hash, channel, event_type, card_slug, payload_json, received_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    event_hash,
                    channel,
                    event_type,
                    card_slug,
                    redact_secrets(json.dumps(payload, default=str)),
                    utc_now().isoformat(),
                ),
            )
        return cur.rowcount == 1

    # --- Audit log ---

    def append_audit_log(self, event_type: str, mode: str, actor: str, decision: str, payload: dict[str, Any]) -> None:
        safe_json = redact_secrets(json.dumps(payload, default=str, ensure_ascii=False))
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_logs (event_type, mode, actor, decision, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (event_type, mode, actor, decision, safe_json, utc_now().isoformat()),
            )
