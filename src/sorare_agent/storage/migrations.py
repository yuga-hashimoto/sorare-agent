"""Ordered, idempotent SQLite schema migrations using PRAGMA user_version."""

from __future__ import annotations

import sqlite3


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _apply_migration_1(conn: sqlite3.Connection) -> None:
    additions = {
        "card_snapshots": [("in_season", "INTEGER")],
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


def apply_migrations(conn: sqlite3.Connection) -> None:
    migrations = {1: _apply_migration_1}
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
