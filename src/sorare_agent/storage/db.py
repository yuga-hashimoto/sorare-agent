"""SQLite WAL storage repository for market state, paper/live ledgers, and audit logs."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sorare_agent.models import (
    SECONDARY_DEAL_TYPE,
    CompetitionSpec,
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
from sorare_agent.storage.market import (
    fresh_market_evidence,
    get_competitions,
    save_competitions,
)
from sorare_agent.storage.migrations import apply_migrations
from sorare_agent.storage.orders import get_unresolved_orders, resolve_unknown_order
from sorare_agent.storage.risk import (
    compute_concentration_exposure,
    compute_daily_stats,
    pool_modes,
)

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def _bool_to_db(value: bool | None) -> int | None:
    return None if value is None else int(bool(value))


def _db_to_bool(value: Any) -> bool | None:
    return None if value is None else bool(value)


def _parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


class Database:
    """Thread-safe SQLite repository with WAL mode and ordered schema migrations."""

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
        except sqlite3.Error:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def immediate_connect(self) -> Iterator[sqlite3.Connection]:
        """Open a connection and acquire SQLite's write lock via BEGIN IMMEDIATE."""
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except sqlite3.Error:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        ddl = SCHEMA_PATH.read_text(encoding="utf-8")
        with self.connect() as conn:
            conn.executescript(ddl)
            apply_migrations(conn)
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
                    ask_price_eur, floor_price_eur, listing_id, listing_type, currency, observed_at, in_season
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    _bool_to_db(listing.in_season),
                ),
            )

    def record_floor_snapshot(
        self,
        *,
        player_slug: str,
        rarity: Rarity,
        in_season: bool,
        floor_price_eur: float,
        card_slug: str = "",
        listing_id: str | None = None,
        currency: SupportedCurrency = SupportedCurrency.EUR,
        observed_at: datetime | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO card_snapshots (
                    card_slug, asset_id, player_slug, rarity, club_slug, league_slug,
                    ask_price_eur, floor_price_eur, listing_id, listing_type, currency, observed_at, in_season
                ) VALUES (?, '', ?, ?, 'unknown', 'unknown', ?, ?, ?, 'single_sale_offer', ?, ?, ?)
                """,
                (
                    card_slug or f"{player_slug}-{rarity.value}",
                    player_slug,
                    rarity.value,
                    floor_price_eur,
                    floor_price_eur,
                    listing_id,
                    currency.value,
                    (observed_at or utc_now()).isoformat(),
                    _bool_to_db(in_season),
                ),
            )

    def record_sale(self, sale: SaleRecord) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO market_sales (
                    sale_id, player_slug, card_slug, rarity, price_eur, currency, deal_type, sold_at, in_season
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    _bool_to_db(sale.in_season),
                ),
            )
            return cur.rowcount == 1

    def _sales_from_rows(self, rows: Sequence[sqlite3.Row]) -> list[SaleRecord]:
        return [
            SaleRecord(
                sale_id=r["sale_id"],
                player_slug=r["player_slug"],
                card_slug=r["card_slug"],
                rarity=Rarity(r["rarity"]),
                price_eur=r["price_eur"],
                currency=SupportedCurrency(r["currency"]),
                deal_type=r["deal_type"],
                in_season=_db_to_bool(r["in_season"]),
                sold_at=_parse_iso(r["sold_at"]),
            )
            for r in rows
        ]

    def get_recent_sales(
        self,
        player_slug: str,
        rarity: Rarity,
        in_season: bool,
        days: float = 30,
        *,
        deal_types: Sequence[str] = (SECONDARY_DEAL_TYPE,),
        conn: sqlite3.Connection | None = None,
    ) -> list[SaleRecord]:
        if in_season is None:
            raise ValueError("in_season season class is required")
        if not deal_types:
            return []
        cutoff = (utc_now() - timedelta(days=days)).isoformat()
        placeholders = ",".join("?" for _ in deal_types)
        sql = f"""
            SELECT * FROM market_sales
            WHERE player_slug = ? AND rarity = ? AND in_season = ? AND deal_type IN ({placeholders})
              AND sold_at >= ?
            ORDER BY sold_at DESC
        """
        params: list[Any] = [player_slug, rarity.value, int(in_season), *deal_types, cutoff]
        if conn is not None:
            rows = conn.execute(sql, params).fetchall()
        else:
            with self.connect() as own_conn:
                rows = own_conn.execute(sql, params).fetchall()
        return self._sales_from_rows(rows)

    def get_latest_floor(self, player_slug: str, rarity: Rarity, in_season: bool) -> float | None:
        if in_season is None:
            raise ValueError("in_season season class is required")
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT floor_price_eur FROM card_snapshots
                WHERE player_slug = ? AND rarity = ? AND in_season = ?
                ORDER BY observed_at DESC LIMIT 1
                """,
                (player_slug, rarity.value, int(in_season)),
            ).fetchone()
        return float(row["floor_price_eur"]) if row else None

    def get_latest_floor_observation(
        self, player_slug: str, rarity: Rarity, in_season: bool
    ) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT floor_price_eur, observed_at FROM card_snapshots
                WHERE player_slug = ? AND rarity = ? AND in_season = ?
                ORDER BY observed_at DESC LIMIT 1
                """,
                (player_slug, rarity.value, int(in_season)),
            ).fetchone()
        return dict(row) if row else None

    def get_market_evidence(
        self,
        player_slug: str,
        rarity: Rarity,
        in_season: bool,
        *,
        max_age_hours: float,
        days: float = 30,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Return fresh secondary sales and floor snapshot for season class, or empty fields."""
        return fresh_market_evidence(
            self,
            player_slug,
            rarity,
            in_season,
            max_age_hours=max_age_hours,
            days=days,
            now=now,
        )

    # --- Competitions ---

    def save_competitions(self, competitions: list[CompetitionSpec]) -> None:
        save_competitions(self, competitions)

    def get_competitions(self) -> list[CompetitionSpec]:
        return get_competitions(self)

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

    # --- Trade intents, claims, expiry ---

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

    def expire_pending_intents(self, ttl_minutes: float, now: datetime | None = None) -> int:
        ref = now or utc_now()
        cutoff = (ref - timedelta(minutes=ttl_minutes)).isoformat()
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE trade_intents SET status = 'expired', updated_at = ?
                WHERE status = 'pending_approval' AND created_at < ?
                """,
                (ref.isoformat(), cutoff),
            )
            return cur.rowcount

    def claim_pending_intent(
        self, intent_id: str, ttl_minutes: float, now: datetime | None = None
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically transition pending_approval -> executing (or expire)."""
        ref = now or utc_now()
        cutoff = (ref - timedelta(minutes=ttl_minutes)).isoformat()
        with self.immediate_connect() as conn:
            row = conn.execute("SELECT * FROM trade_intents WHERE intent_id = ?", (intent_id,)).fetchone()
            if row is None:
                return "not_found", None
            record = dict(row)
            if record["status"] != "pending_approval":
                return "invalid_state", record
            if _parse_iso(str(record["created_at"])) < _parse_iso(cutoff):
                conn.execute(
                    "UPDATE trade_intents SET status = 'expired', updated_at = ? WHERE intent_id = ?",
                    (ref.isoformat(), intent_id),
                )
                record["status"] = "expired"
                return "expired", record
            cur = conn.execute(
                """
                UPDATE trade_intents SET status = 'executing', updated_at = ?
                WHERE intent_id = ? AND status = 'pending_approval'
                """,
                (ref.isoformat(), intent_id),
            )
            if cur.rowcount != 1:
                latest = conn.execute("SELECT * FROM trade_intents WHERE intent_id = ?", (intent_id,)).fetchone()
                return "invalid_state", dict(latest) if latest else None
            record["status"] = "executing"
            return "claimed", record

    # --- Orders & positions ---

    def insert_order_row(
        self,
        conn: sqlite3.Connection,
        *,
        order_id: str,
        intent: TradeIntent,
        mode: str,
        status: str,
        created_at: str | None = None,
    ) -> None:
        now = created_at or utc_now().isoformat()
        conn.execute(
            """
            INSERT INTO orders (
                order_id, intent_id, mode, action, card_slug, player_slug, club_slug, league_slug,
                rarity, price_eur, fee_eur, slippage_eur, status, created_at, in_season, error_message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, ?, '')
            """,
            (
                order_id,
                intent.intent_id,
                mode,
                intent.action.value,
                intent.card_slug,
                intent.player_slug,
                intent.club_slug,
                intent.league_slug,
                intent.rarity.value,
                intent.price_eur,
                intent.fee_eur,
                status,
                now,
                _bool_to_db(intent.in_season),
            ),
        )

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        return dict(row) if row else None

    def get_unresolved_orders(self) -> list[dict[str, Any]]:
        return get_unresolved_orders(self)

    def mark_order_failed(self, order_id: str, reason: str = "") -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE orders SET status = 'failed', error_message = ? WHERE order_id = ?",
                (reason[:1000], order_id),
            )

    def mark_order_unknown(self, order_id: str, reason: str = "") -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE orders SET status = 'unknown', error_message = ? WHERE order_id = ?",
                (reason[:1000], order_id),
            )

    def mark_order_open(self, order_id: str, external_id: str | None) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE orders SET status = 'open', external_id = ? WHERE order_id = ?",
                (external_id, order_id),
            )

    def complete_order(self, order_id: str, external_id: str | None, *, status: str = "filled") -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE orders SET status = ?, external_id = ? WHERE order_id = ?",
                (status, external_id, order_id),
            )

    def finalize_buy_order(
        self,
        order_id: str,
        external_id: str | None,
        *,
        target_exit_eur: float,
        current_floor_eur: float,
    ) -> str:
        """Mark a buy order filled and create its open position (idempotent)."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
                if row is None:
                    raise ValueError(f"Order {order_id} not found")
                if row["status"] == "filled" and row["position_id"]:
                    conn.execute("COMMIT")
                    return str(row["position_id"])
                position_id = str(row["position_id"] or f"pos-{order_id}")
                conn.execute(
                    """
                    UPDATE orders SET status = 'filled', external_id = ?, position_id = ?
                    WHERE order_id = ?
                    """,
                    (external_id, position_id, order_id),
                )
                now = utc_now().isoformat()
                conn.execute(
                    """
                    INSERT OR IGNORE INTO positions (
                        position_id, mode, card_slug, player_slug, club_slug, league_slug, rarity,
                        entry_price_eur, entry_fee_eur, target_exit_eur, current_floor_eur, status,
                        opened_at, in_season, order_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?)
                    """,
                    (
                        position_id,
                        row["mode"],
                        row["card_slug"],
                        row["player_slug"],
                        row["club_slug"],
                        row["league_slug"],
                        row["rarity"],
                        float(row["price_eur"]),
                        float(row["fee_eur"] or 0.0),
                        target_exit_eur,
                        current_floor_eur,
                        now,
                        row["in_season"],
                        order_id,
                    ),
                )
                conn.execute("COMMIT")
                return position_id
            except sqlite3.Error:
                conn.execute("ROLLBACK")
                raise

    def resolve_unknown_order(
        self,
        order_id: str,
        outcome: str,
        *,
        target_exit_eur: float | None = None,
        current_floor_eur: float | None = None,
        min_submitting_age_minutes: float = 10.0,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Resolve an 'unknown' order or a stale crashed 'submitting' order."""
        return resolve_unknown_order(
            self,
            order_id,
            outcome,
            target_exit_eur=target_exit_eur,
            current_floor_eur=current_floor_eur,
            min_submitting_age_minutes=min_submitting_age_minutes,
            now=now,
        )

    def get_daily_stats(
        self,
        mode: str,
        day_utc: datetime | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, float | int]:
        if conn is not None:
            return compute_daily_stats(conn, mode, day_utc)
        with self.connect() as own_conn:
            return compute_daily_stats(own_conn, mode, day_utc)

    def get_concentration_exposure(
        self, mode: str, conn: sqlite3.Connection | None = None
    ) -> dict[str, Any]:
        if conn is not None:
            return compute_concentration_exposure(conn, mode)
        with self.connect() as own_conn:
            return compute_concentration_exposure(own_conn, mode)

    def get_open_positions(self, mode: str) -> list[dict[str, Any]]:
        modes = pool_modes(mode)
        if len(modes) == 1:
            where = "mode = ?"
            params: tuple[str, ...] = modes
        else:
            where = f"mode IN ({','.join('?' for _ in modes)})"
            params = modes
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM positions WHERE {where} AND status = 'open' ORDER BY opened_at ASC",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def get_closed_positions(self, mode: str) -> list[dict[str, Any]]:
        modes = pool_modes(mode)
        if len(modes) == 1:
            where = "mode = ?"
            params: tuple[str, ...] = modes
        else:
            where = f"mode IN ({','.join('?' for _ in modes)})"
            params = modes
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM positions WHERE {where} AND status = 'closed' ORDER BY closed_at DESC",
                params,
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
            row = conn.execute(
                "SELECT consecutive_api_errors, tripped FROM circuit_breaker_state WHERE id = 1"
            ).fetchone()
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
