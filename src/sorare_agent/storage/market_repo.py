"""Market snapshots, sales, floors, fetch-state, and scan-state repository mixin."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sorare_agent.models import (
    AMBIGUOUS_DEAL_TYPES,
    SECONDARY_DEAL_TYPE,
    MarketListing,
    Rarity,
    SaleRecord,
    SupportedCurrency,
    utc_now,
)
from sorare_agent.secrets import redact_secrets
from sorare_agent.storage.market import fresh_market_evidence


def _bool_to_db(value: bool | None) -> int | None:
    return None if value is None else int(bool(value))


def _db_to_bool(value: Any) -> bool | None:
    return None if value is None else bool(value)


class MarketRepositoryMixin:
    """Mixin implementing market/evidence persistence; requires connect() from Database."""

    connect: Any

    def _parse_iso(self, value: str) -> datetime:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)

    def record_listing(self, listing: MarketListing) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO card_snapshots (
                    card_slug, asset_id, player_slug, rarity, club_slug, league_slug,
                    ask_price_eur, floor_price_eur, listing_id, listing_type, currency, observed_at, in_season,
                    snapshot_kind
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'listing')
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
                    ask_price_eur, floor_price_eur, listing_id, listing_type, currency, observed_at, in_season,
                    snapshot_kind
                ) VALUES (?, '', ?, ?, 'unknown', 'unknown', ?, ?, ?, 'single_sale_offer', ?, ?, ?, 'floor')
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
            existing = conn.execute(
                "SELECT deal_type, in_season FROM market_sales WHERE sale_id = ?",
                (sale.sale_id,),
            ).fetchone()
            params = (
                sale.player_slug,
                sale.card_slug,
                sale.rarity.value,
                sale.price_eur,
                sale.currency.value,
                sale.deal_type,
                sale.sold_at.isoformat(),
                _bool_to_db(sale.in_season),
            )
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO market_sales (
                        sale_id, player_slug, card_slug, rarity, price_eur, currency, deal_type, sold_at, in_season
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sale.sale_id, *params),
                )
                return True
            # Re-sync must overwrite ambiguous legacy rows (plain 'TokenOffer') with the specific type.
            conn.execute(
                """
                UPDATE market_sales
                SET player_slug = ?, card_slug = ?, rarity = ?, price_eur = ?, currency = ?,
                    deal_type = ?, sold_at = ?, in_season = COALESCE(in_season, ?)
                WHERE sale_id = ?
                """,
                (*params, sale.sale_id),
            )
            old_type = str(existing["deal_type"] or "")
            return old_type != sale.deal_type or old_type in AMBIGUOUS_DEAL_TYPES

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
                sold_at=self._parse_iso(r["sold_at"]),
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
        self, player_slug: str, rarity: Rarity, in_season: bool, *, floor_only: bool = False
    ) -> dict[str, Any] | None:
        kind_clause = " AND snapshot_kind != 'listing'" if floor_only else ""
        with self.connect() as conn:
            row = conn.execute(
                f"""
                SELECT floor_price_eur, observed_at, listing_id, card_slug FROM card_snapshots
                WHERE player_slug = ? AND rarity = ? AND in_season = ?{kind_clause}
                ORDER BY observed_at DESC LIMIT 1
                """,
                (player_slug, rarity.value, int(in_season)),
            ).fetchone()
        return dict(row) if row else None

    def get_competing_floor(
        self,
        player_slug: str,
        rarity: Rarity,
        in_season: bool,
        *,
        exclude_listing_id: str | None,
        max_age_hours: float = 72.0,
        now: datetime | None = None,
    ) -> float | None:
        """Lowest other observed ask/floor for the same player and season class."""
        ref = now or utc_now()
        cutoff = (ref - timedelta(hours=max_age_hours)).isoformat()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT ask_price_eur, floor_price_eur, listing_id FROM card_snapshots
                WHERE player_slug = ? AND rarity = ? AND in_season = ? AND observed_at >= ?
                """,
                (player_slug, rarity.value, int(in_season), cutoff),
            ).fetchall()
        prices: list[float] = []
        for row in rows:
            listing_id = row["listing_id"]
            if exclude_listing_id is not None and listing_id == exclude_listing_id:
                continue
            ask = row["ask_price_eur"]
            floor = row["floor_price_eur"]
            value = ask if ask is not None and float(ask) > 0 else floor
            if value is not None and float(value) > 0:
                prices.append(float(value))
        return min(prices) if prices else None

    def get_sales_for_fill(
        self,
        *,
        deal_types: Sequence[str],
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[SaleRecord]:
        """Return stored sales in chronological order for paper matching/backtests."""
        if not deal_types:
            return []
        clauses = [f"deal_type IN ({','.join('?' for _ in deal_types)})", "in_season IS NOT NULL"]
        params: list[Any] = list(deal_types)
        if since is not None:
            clauses.append("sold_at > ?")
            params.append(since.isoformat())
        if until is not None:
            clauses.append("sold_at <= ?")
            params.append(until.isoformat())
        sql = f"SELECT * FROM market_sales WHERE {' AND '.join(clauses)} ORDER BY sold_at ASC, sale_id ASC"
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return self._sales_from_rows(rows)

    def record_agent_decision(
        self,
        *,
        cycle_id: str,
        agent: str,
        action: str,
        inputs: dict[str, Any],
        output: dict[str, Any],
        reason: str,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO agent_decisions (
                    cycle_id, agent, action, inputs_json, output_json, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cycle_id,
                    agent,
                    action,
                    redact_secrets(json.dumps(inputs, default=str)),
                    redact_secrets(json.dumps(output, default=str)),
                    reason[:1000],
                    utc_now().isoformat(),
                ),
            )

    def get_agent_decisions(self, cycle_id: str | None = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if cycle_id is None:
                rows = conn.execute("SELECT * FROM agent_decisions ORDER BY id ASC").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM agent_decisions WHERE cycle_id = ? ORDER BY id ASC",
                    (cycle_id,),
                ).fetchall()
        return [dict(r) for r in rows]

    def set_market_fee_bps(self, fee_bps: int) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO market_config (id, market_fee_bps, updated_at) VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET market_fee_bps = excluded.market_fee_bps, updated_at = excluded.updated_at
                """,
                (int(fee_bps), utc_now().isoformat()),
            )

    def get_market_fee_bps(self) -> int | None:
        with self.connect() as conn:
            row = conn.execute("SELECT market_fee_bps FROM market_config WHERE id = 1").fetchone()
        if row is None or row["market_fee_bps"] is None:
            return None
        return int(row["market_fee_bps"])

    def get_market_evidence(
        self,
        player_slug: str,
        rarity: Rarity,
        in_season: bool,
        *,
        max_age_hours: float,
        days: float = 30,
        now: datetime | None = None,
        floor_only: bool = False,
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
            floor_only=floor_only,
        )

    def record_market_fetch(
        self,
        player_slug: str,
        rarity: Rarity,
        in_season: bool,
        *,
        fetched_at: datetime | None = None,
        sales: bool = True,
        floor: bool = True,
    ) -> None:
        ts = (fetched_at or utc_now()).isoformat()
        with self.connect() as conn:
            existing = conn.execute(
                """
                SELECT sales_fetched_at, floor_fetched_at FROM market_fetch_state
                WHERE player_slug = ? AND rarity = ? AND in_season = ?
                """,
                (player_slug, rarity.value, int(in_season)),
            ).fetchone()
            old_sales = str(existing["sales_fetched_at"]) if existing and existing["sales_fetched_at"] else None
            old_floor = str(existing["floor_fetched_at"]) if existing and existing["floor_fetched_at"] else None
            new_sales = ts if sales else old_sales
            new_floor = ts if floor else old_floor
            conn.execute(
                """
                INSERT INTO market_fetch_state (
                    player_slug, rarity, in_season, sales_fetched_at, floor_fetched_at, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(player_slug, rarity, in_season) DO UPDATE SET
                    sales_fetched_at = excluded.sales_fetched_at,
                    floor_fetched_at = excluded.floor_fetched_at,
                    fetched_at = excluded.fetched_at
                """,
                (player_slug, rarity.value, int(in_season), new_sales, new_floor, ts),
            )

    def get_market_fetch_state(
        self, player_slug: str, rarity: Rarity, in_season: bool
    ) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT sales_fetched_at, floor_fetched_at, fetched_at FROM market_fetch_state
                WHERE player_slug = ? AND rarity = ? AND in_season = ?
                """,
                (player_slug, rarity.value, int(in_season)),
            ).fetchone()
        return dict(row) if row else {}

    def get_market_fetch_time(
        self, player_slug: str, rarity: Rarity, in_season: bool
    ) -> datetime | None:
        raw = self.get_market_fetch_state(player_slug, rarity, in_season).get("fetched_at")
        if not raw:
            return None
        parsed = datetime.fromisoformat(str(raw))
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)

    def get_scan_state(self) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM scan_state WHERE id = 1").fetchone()
        if row is None:
            return {
                "last_scan_at": None,
                "resume_cursor": None,
                "resume_updated_after": None,
                "coverage_partial": False,
            }
        return {
            "last_scan_at": row["last_scan_at"],
            "resume_cursor": row["resume_cursor"],
            "resume_updated_after": row["resume_updated_after"],
            "coverage_partial": bool(row["coverage_partial"]),
        }

    def save_scan_state(
        self,
        *,
        last_scan_at: str | None,
        resume_cursor: str | None = None,
        resume_updated_after: str | None = None,
        coverage_partial: bool = False,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO scan_state (
                    id, last_scan_at, resume_cursor, resume_updated_after, coverage_partial, updated_at
                ) VALUES (1, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    last_scan_at = excluded.last_scan_at,
                    resume_cursor = excluded.resume_cursor,
                    resume_updated_after = excluded.resume_updated_after,
                    coverage_partial = excluded.coverage_partial,
                    updated_at = excluded.updated_at
                """,
                (
                    last_scan_at,
                    resume_cursor,
                    resume_updated_after,
                    int(coverage_partial),
                    utc_now().isoformat(),
                ),
            )
