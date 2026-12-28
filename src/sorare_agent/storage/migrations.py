"""Ordered, idempotent SQLite schema migrations using PRAGMA user_version."""

from __future__ import annotations

import sqlite3


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _apply_migration_1(conn: sqlite3.Connection) -> None:
    additions = {
        "card_snapshots": [
            ("in_season", "INTEGER"),
            ("snapshot_kind", "TEXT NOT NULL DEFAULT 'floor'"),
        ],
        "market_sales": [("in_season", "INTEGER")],
        "positions": [("in_season", "INTEGER"), ("order_id", "TEXT")],
        "orders": [
            ("position_id", "TEXT"),
            ("in_season", "INTEGER"),
            ("error_message", "TEXT NOT NULL DEFAULT ''"),
        ],
    }
    for table, cols in additions.items():
        existing = _columns(conn, table)
        for name, decl in cols:
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS competitions (
            leaderboard_id TEXT PRIMARY KEY,
            slug TEXT NOT NULL,
            display_name TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_card_snapshots_season "
        "ON card_snapshots(player_slug, rarity, in_season, observed_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_market_sales_season "
        "ON market_sales(player_slug, rarity, in_season, deal_type, sold_at)"
    )


def _apply_migration_2(conn: sqlite3.Connection) -> None:
    additions = {
        "card_snapshots": [("in_season", "INTEGER")],
        "positions": [
            ("in_season", "INTEGER"),
            ("order_id", "TEXT"),
            ("strategy", "TEXT NOT NULL DEFAULT 'taker'"),
            ("sellable_after", "TEXT"),
            ("bought_with_discount_credits", "INTEGER NOT NULL DEFAULT 0"),
        ],
        "orders": [
            ("position_id", "TEXT"),
            ("in_season", "INTEGER"),
            ("error_message", "TEXT NOT NULL DEFAULT ''"),
            ("strategy", "TEXT NOT NULL DEFAULT 'taker'"),
        ],
    }
    for table, cols in additions.items():
        existing = _columns(conn, table)
        for name, decl in cols:
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cycle_id TEXT NOT NULL,
            agent TEXT NOT NULL,
            action TEXT NOT NULL,
            inputs_json TEXT NOT NULL,
            output_json TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_decisions_cycle ON agent_decisions(cycle_id, id)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS paper_listings (
            listing_id TEXT PRIMARY KEY,
            position_id TEXT NOT NULL,
            card_slug TEXT NOT NULL,
            player_slug TEXT NOT NULL,
            rarity TEXT NOT NULL,
            in_season INTEGER,
            list_price_eur REAL NOT NULL,
            target_exit_eur REAL NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            listed_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            filled_at TEXT,
            exit_sale_id TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_paper_listings_status ON paper_listings(status, position_id)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS paper_maker_orders (
            order_id TEXT PRIMARY KEY,
            intent_id TEXT NOT NULL,
            card_slug TEXT NOT NULL,
            player_slug TEXT NOT NULL,
            club_slug TEXT NOT NULL DEFAULT 'unknown',
            league_slug TEXT NOT NULL DEFAULT 'unknown',
            rarity TEXT NOT NULL,
            in_season INTEGER,
            bid_price_eur REAL NOT NULL,
            target_exit_eur REAL NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            filled_at TEXT,
            matched_sale_id TEXT,
            position_id TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_paper_maker_orders_status ON paper_maker_orders(status, expires_at)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS paper_matched_sales (
            sale_id TEXT PRIMARY KEY,
            match_type TEXT NOT NULL,
            ref_id TEXT NOT NULL,
            matched_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS backtest_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy TEXT NOT NULL,
            queue INTEGER NOT NULL,
            verdict TEXT NOT NULL,
            ci_lower_eur REAL,
            mean_profit_eur REAL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS market_config (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            market_fee_bps INTEGER,
            updated_at TEXT NOT NULL
        )
        """
    )


def _apply_migration_3(conn: sqlite3.Connection) -> None:
    additions = {
        "positions": [("asset_id", "TEXT NOT NULL DEFAULT ''")],
        "paper_maker_orders": [("asset_id", "TEXT NOT NULL DEFAULT ''")],
    }
    for table, cols in additions.items():
        existing = _columns(conn, table)
        for name, decl in cols:
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS market_fetch_state (
            player_slug TEXT NOT NULL,
            rarity TEXT NOT NULL,
            in_season INTEGER NOT NULL,
            sales_fetched_at TEXT,
            floor_fetched_at TEXT,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (player_slug, rarity, in_season)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS scan_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            last_scan_at TEXT,
            resume_cursor TEXT,
            resume_updated_after TEXT,
            coverage_partial INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
        """
    )


def apply_migrations(conn: sqlite3.Connection) -> None:
    migrations = {1: _apply_migration_1, 2: _apply_migration_2, 3: _apply_migration_3}
    latest = max(migrations)
    if conn.in_transaction:
        conn.commit()
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if current >= latest:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        for version in sorted(migrations):
            if version > current:
                migrations[version](conn)
                conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
        raise
