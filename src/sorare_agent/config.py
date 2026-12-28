"""Deterministic configuration, execution mode management, and double-lock validation."""

from __future__ import annotations

import os
from enum import StrEnum
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, Field

AUTO_CONFIRM_PHRASE = "I_UNDERSTAND_REAL_FUNDS_AT_RISK"


class ExecutionMode(StrEnum):
    PAPER = "paper"
    APPROVAL = "approval"
    AUTO = "auto"


class AgentConfig(BaseModel):
    """Runtime configuration without raw secrets (secrets live in secrets.py)."""

    mode: ExecutionMode = ExecutionMode.PAPER
    confirm_auto_trading: str = ""
    guardrails_enabled: bool = True

    sport: str = "FOOTBALL"
    rarity: str = "limited"

    # Hard budget & risk guardrails (EUR)
    max_budget_eur: float = Field(default=100.0, gt=0)
    max_trade_eur: float = Field(default=20.0, gt=0)
    max_daily_spend_eur: float = Field(default=40.0, gt=0)
    max_daily_trades: int = Field(default=5, ge=1)
    max_daily_loss_eur: float = Field(default=15.0, gt=0)
    min_listing_ratio_to_median: float = Field(default=0.80, gt=0.0, le=1.0)
    max_consecutive_api_errors: int = Field(default=5, ge=1)
    anomaly_price_deviation_ratio: float = Field(default=0.60, gt=0.0, lt=1.0)

    # Staged approval lifetime and maximum age of DB evidence trusted by MCP intents
    pending_intent_ttl_minutes: float = Field(default=10.0, gt=0)
    max_evidence_age_hours: float = Field(default=72.0, gt=0)
    max_evidence_age_days: float | None = Field(default=None, gt=0)
    stuck_order_ttl_minutes: float = Field(default=10.0, gt=0)

    # Pre-signing authorization amount sanity tolerance (default 3% over intent price)
    authorization_amount_tolerance_ratio: float = Field(default=0.03, ge=0.0, lt=1.0)
    max_authorization_overage_ratio: float | None = Field(default=None, ge=0.0, lt=1.0)

    @property
    def effective_max_evidence_age_hours(self) -> float:
        if self.max_evidence_age_days is not None:
            return float(self.max_evidence_age_days) * 24.0
        return float(self.max_evidence_age_hours)

    @property
    def effective_authorization_tolerance_ratio(self) -> float:
        if self.max_authorization_overage_ratio is not None:
            return float(self.max_authorization_overage_ratio)
        return float(self.authorization_amount_tolerance_ratio)

    # Portfolio & inventory concentration limits
    max_holding_days: int = Field(default=21, ge=1)
    max_per_player_eur: float = Field(default=25.0, gt=0)
    max_per_club_eur: float = Field(default=40.0, gt=0)
    max_per_league_eur: float = Field(default=60.0, gt=0)
    stop_loss_floor_drop_pct: float = Field(default=0.25, gt=0.0, lt=1.0)

    # Trading valuation thresholds (defaults reflect typical EUR 0.7-7 cards)
    market_fee_bps: int = Field(default=500, ge=0)  # 5.0% default secondary fee fallback
    fx_spread_bps: int = Field(default=150, ge=0)  # 1.5% FX/crypto volatility buffer
    min_net_profit_eur: float = Field(default=0.30, ge=0.0)
    min_expected_roi: float = Field(default=0.15, ge=0.0)
    min_recent_sales_30d: int = Field(default=3, ge=0)
    max_estimated_days_to_sell: float = Field(default=14.0, gt=0.0)

    # Evidence quality / conservative valuation parameters
    recency_half_life_days: float = Field(default=14.0, gt=0.0)
    floor_undercut_pct: float = Field(default=0.02, ge=0.0, lt=0.5)
    max_sales_dispersion_ratio: float = Field(default=0.50, gt=0.0)
    max_sale_age_days: float = Field(default=14.0, gt=0.0)
    falling_trend_ratio: float = Field(default=0.85, gt=0.0, le=1.0)
    base_slippage_pct: float = Field(default=0.01, ge=0.0, lt=0.5)
    max_extra_slippage_pct: float = Field(default=0.05, ge=0.0, lt=0.5)

    # Strategy parameters
    maker_bid_ratio_to_median: float = Field(default=0.80, gt=0.0, lt=1.0)
    maker_bid_ttl_hours: float = Field(default=72.0, gt=0.0)
    taker_entry_ratio_to_median: float = Field(default=0.90, gt=0.0, lt=1.0)
    discount_credit_lock_days: int = Field(default=14, ge=0)

    # Exit agent rules
    exit_repricing_interval_days: float = Field(default=7.0, gt=0.0)
    exit_repricing_step_pct: float = Field(default=0.05, ge=0.0, lt=0.5)
    exit_bid_discount: float = Field(default=0.03, ge=0.0, lt=0.5)

    # Scan pipeline bounds (freshness TTL uses effective_max_evidence_age_hours)
    scan_page_size: int = Field(default=20, ge=1)
    scan_max_pages: int = Field(default=4, ge=1)
    scan_request_budget: int = Field(default=40, ge=1)
    scan_sales_lookback_days: float = Field(default=30.0, gt=0.0)

    # Backtest and readiness gates
    backtest_capture_probability: float = Field(default=0.25, ge=0.0, le=1.0)
    backtest_seed: int = 42
    backtest_bootstrap_resamples: int = Field(default=1000, ge=1)
    backtest_min_queue3_trades: int = Field(default=30, ge=1)
    backtest_min_distinct_players: int = Field(default=5, ge=1)
    backtest_min_half_trades: int = Field(default=10, ge=1)
    readiness_min_closed_trades: int = Field(default=20, ge=1)
    readiness_min_days: float = Field(default=14.0, gt=0.0)
    readiness_max_drawdown_eur: float = Field(default=15.0, gt=0.0)
    scout_first_lookback_minutes: float = Field(default=15.0, gt=0.0)

    # Endpoints & paths
    graphql_url: str = "https://api.sorare.com/graphql"
    ws_url: str = "wss://ws.sorare.com/cable"
    db_path: Path = Path("data/sorare_agent.db")
    audit_log_path: Path = Path("logs/audit.jsonl")
    reports_dir: Path = Path("reports")
    kill_switch_file: Path = Path("STOP")

    # Rate limit safety margin (official API Key limit: 200 req/min; stay well below)
    rate_limit_rpm: int = Field(default=60, ge=1, le=180)
    max_query_depth: int = Field(default=10, ge=1, le=12)
    max_payload_bytes: int = Field(default=32768, ge=1024)

    # Optional notifications & external news feeds
    webhook_url: str = ""
    webhook_type: str = "generic"
    news_feed_urls: list[str] = Field(default_factory=list)

    @property
    def is_kill_switch_active(self) -> bool:
        return self.kill_switch_file.exists()

    @property
    def is_auto_double_locked_open(self) -> bool:
        """Auto execution requires explicit double-lock AND active guardrails AND no STOP file."""
        return (
            self.mode == ExecutionMode.AUTO
            and self.confirm_auto_trading == AUTO_CONFIRM_PHRASE
            and self.guardrails_enabled
            and not self.is_kill_switch_active
        )

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> AgentConfig:
        if env_file and env_file.exists():
            load_dotenv(env_file, override=False)
        else:
            load_dotenv(override=False)

        mode_raw = os.getenv("SORARE_MODE", "paper").strip().lower()
        mode = ExecutionMode(mode_raw) if mode_raw in {m.value for m in ExecutionMode} else ExecutionMode.PAPER
        feeds_raw = os.getenv("SORARE_NEWS_FEEDS", "").strip()
        feeds = [u.strip() for u in feeds_raw.split(",") if u.strip()]

        return cls(
            mode=mode,
            confirm_auto_trading=os.getenv("SORARE_CONFIRM_AUTO_TRADING", "").strip(),
            sport=os.getenv("SORARE_SPORT", "FOOTBALL").strip().upper(),
            rarity=os.getenv("SORARE_RARITY", "limited").strip().lower(),
            max_budget_eur=float(os.getenv("SORARE_MAX_BUDGET_EUR", "100.0")),
            max_trade_eur=float(os.getenv("SORARE_MAX_TRADE_EUR", "20.0")),
            max_daily_spend_eur=float(os.getenv("SORARE_MAX_DAILY_SPEND_EUR", "40.0")),
            max_daily_trades=int(os.getenv("SORARE_MAX_DAILY_TRADES", "5")),
            max_daily_loss_eur=float(os.getenv("SORARE_MAX_DAILY_LOSS_EUR", "15.0")),
            min_listing_ratio_to_median=float(os.getenv("SORARE_MIN_LISTING_RATIO_TO_MEDIAN", "0.80")),
            graphql_url=os.getenv("SORARE_GRAPHQL_URL", "https://api.sorare.com/graphql"),
            ws_url=os.getenv("SORARE_WS_URL", "wss://ws.sorare.com/cable"),
            db_path=Path(os.getenv("SORARE_DB_PATH", "data/sorare_agent.db")),
            audit_log_path=Path(os.getenv("SORARE_AUDIT_LOG_PATH", "logs/audit.jsonl")),
            reports_dir=Path(os.getenv("SORARE_REPORTS_DIR", "reports")),
            kill_switch_file=Path(os.getenv("SORARE_KILL_SWITCH_FILE", "STOP")),
            pending_intent_ttl_minutes=float(os.getenv("SORARE_PENDING_INTENT_TTL_MINUTES", "10")),
            stuck_order_ttl_minutes=float(os.getenv("SORARE_STUCK_ORDER_TTL_MINUTES", "10")),
            authorization_amount_tolerance_ratio=float(
                os.getenv("SORARE_AUTHORIZATION_AMOUNT_TOLERANCE_RATIO", "0.03")
            ),
            max_evidence_age_hours=float(os.getenv("SORARE_MAX_EVIDENCE_AGE_HOURS", "72")),
            max_evidence_age_days=(
                float(os.environ["SORARE_MAX_EVIDENCE_AGE_DAYS"])
                if os.getenv("SORARE_MAX_EVIDENCE_AGE_DAYS")
                else None
            ),
            webhook_url=os.getenv("SORARE_WEBHOOK_URL", "").strip(),
            webhook_type=os.getenv("SORARE_WEBHOOK_TYPE", "generic").strip().lower(),
            news_feed_urls=feeds,
            min_net_profit_eur=float(os.getenv("SORARE_MIN_NET_PROFIT_EUR", "0.30")),
            min_expected_roi=float(os.getenv("SORARE_MIN_EXPECTED_ROI", "0.15")),
            maker_bid_ratio_to_median=float(os.getenv("SORARE_MAKER_BID_RATIO_TO_MEDIAN", "0.80")),
            maker_bid_ttl_hours=float(os.getenv("SORARE_MAKER_BID_TTL_HOURS", "72")),
            scan_max_pages=int(os.getenv("SORARE_SCAN_MAX_PAGES", "4")),
            scan_request_budget=int(os.getenv("SORARE_SCAN_REQUEST_BUDGET", "40")),
            backtest_capture_probability=float(os.getenv("SORARE_BACKTEST_CAPTURE_PROBABILITY", "0.25")),
            backtest_seed=int(os.getenv("SORARE_BACKTEST_SEED", "42")),
            backtest_min_queue3_trades=int(os.getenv("SORARE_BACKTEST_MIN_QUEUE3_TRADES", "30")),
            backtest_min_distinct_players=int(os.getenv("SORARE_BACKTEST_MIN_DISTINCT_PLAYERS", "5")),
            backtest_min_half_trades=int(os.getenv("SORARE_BACKTEST_MIN_HALF_TRADES", "10")),
            readiness_max_drawdown_eur=float(os.getenv("SORARE_READINESS_MAX_DRAWDOWN_EUR", "15.0")),
            scout_first_lookback_minutes=float(os.getenv("SORARE_SCOUT_FIRST_LOOKBACK_MINUTES", "15")),
        )
