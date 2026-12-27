PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS card_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    card_slug TEXT NOT NULL,
    asset_id TEXT NOT NULL DEFAULT '',
    player_slug TEXT NOT NULL,
    rarity TEXT NOT NULL,
    club_slug TEXT NOT NULL DEFAULT 'unknown',
    league_slug TEXT NOT NULL DEFAULT 'unknown',
    ask_price_eur REAL,
    floor_price_eur REAL NOT NULL,
    listing_id TEXT,
    listing_type TEXT,
    currency TEXT NOT NULL DEFAULT 'EUR',
    observed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_card_snapshots_player ON card_snapshots(player_slug, rarity, observed_at);
CREATE INDEX IF NOT EXISTS idx_card_snapshots_card ON card_snapshots(card_slug, observed_at);

CREATE TABLE IF NOT EXISTS market_sales (
    sale_id TEXT PRIMARY KEY,
    player_slug TEXT NOT NULL,
    card_slug TEXT NOT NULL,
    rarity TEXT NOT NULL,
    price_eur REAL NOT NULL,
    currency TEXT NOT NULL,
    deal_type TEXT NOT NULL,
    sold_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_market_sales_player ON market_sales(player_slug, rarity, sold_at);

CREATE TABLE IF NOT EXISTS owned_cards (
    card_slug TEXT PRIMARY KEY,
    asset_id TEXT NOT NULL,
    player_slug TEXT NOT NULL,
    player_name TEXT NOT NULL,
    position TEXT NOT NULL,
    rarity TEXT NOT NULL,
    club_slug TEXT NOT NULL DEFAULT 'unknown',
    league_slug TEXT NOT NULL DEFAULT 'unknown',
    age INTEGER NOT NULL DEFAULT 24,
    season_year INTEGER NOT NULL DEFAULT 2026,
    in_season INTEGER NOT NULL DEFAULT 1,
    bonus_pct REAL NOT NULL DEFAULT 0.0,
    l5_avg REAL NOT NULL DEFAULT 50.0,
    l15_avg REAL NOT NULL DEFAULT 50.0,
    projected_score REAL,
    is_injured INTEGER NOT NULL DEFAULT 0,
    is_suspended INTEGER NOT NULL DEFAULT 0,
    has_fixture INTEGER NOT NULL DEFAULT 1,
    cost_basis_eur REAL NOT NULL DEFAULT 0.0,
    acquired_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gameweeks (
    slug TEXT PRIMARY KEY,
    game_week INTEGER NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    cut_off_date TEXT NOT NULL,
    aasm_state TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS news_signals (
    signal_id TEXT PRIMARY KEY,
    player_slug TEXT NOT NULL,
    confidence REAL NOT NULL,
    catalyst_type TEXT NOT NULL,
    horizon_days INTEGER NOT NULL,
    price_impact_pct REAL NOT NULL DEFAULT 0.0,
    score_impact_pts REAL NOT NULL DEFAULT 0.0,
    summary TEXT NOT NULL,
    source_url TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_news_signals_player ON news_signals(player_slug, created_at);

CREATE TABLE IF NOT EXISTS trade_intents (
    intent_id TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    card_slug TEXT NOT NULL,
    player_slug TEXT NOT NULL,
    rarity TEXT NOT NULL,
    price_eur REAL NOT NULL,
    expected_profit_eur REAL NOT NULL,
    expected_roi REAL NOT NULL,
    status TEXT NOT NULL, -- pending_approval | approved | rejected | executed_paper | executed_live | blocked
    mode TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    intent_id TEXT NOT NULL,
    mode TEXT NOT NULL, -- paper | approval | auto
    action TEXT NOT NULL,
    card_slug TEXT NOT NULL,
    player_slug TEXT NOT NULL,
    club_slug TEXT NOT NULL DEFAULT 'unknown',
    league_slug TEXT NOT NULL DEFAULT 'unknown',
    rarity TEXT NOT NULL,
    price_eur REAL NOT NULL,
    fee_eur REAL NOT NULL DEFAULT 0.0,
    slippage_eur REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL, -- filled | open | unfilled | cancelled | settled | pending_approval
    external_id TEXT,
    created_at TEXT NOT NULL,
    settled_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_orders_mode_status ON orders(mode, status, created_at);

CREATE TABLE IF NOT EXISTS positions (
    position_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    card_slug TEXT NOT NULL,
    player_slug TEXT NOT NULL,
    club_slug TEXT NOT NULL DEFAULT 'unknown',
    league_slug TEXT NOT NULL DEFAULT 'unknown',
    rarity TEXT NOT NULL,
    entry_price_eur REAL NOT NULL,
    entry_fee_eur REAL NOT NULL DEFAULT 0.0,
    target_exit_eur REAL NOT NULL,
    current_floor_eur REAL NOT NULL,
    status TEXT NOT NULL, -- open | closed
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    exit_price_eur REAL,
    exit_fee_eur REAL,
    realized_pnl_eur REAL
);
CREATE INDEX IF NOT EXISTS idx_positions_mode_status ON positions(mode, status);

CREATE TABLE IF NOT EXISTS pnl_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL,
    position_id TEXT,
    event_type TEXT NOT NULL, -- realized_trade | mark_to_market | fee
    amount_eur REAL NOT NULL,
    cumulative_pnl_eur REAL NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pnl_mode_date ON pnl_ledger(mode, recorded_at);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    mode TEXT NOT NULL,
    actor TEXT NOT NULL,
    decision TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at);

CREATE TABLE IF NOT EXISTS circuit_breaker_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    tripped INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    consecutive_api_errors INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS actioncable_events (
    event_hash TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    event_type TEXT NOT NULL,
    card_slug TEXT,
    payload_json TEXT NOT NULL,
    received_at TEXT NOT NULL
);
