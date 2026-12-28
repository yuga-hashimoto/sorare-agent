"""Structured domain models validated against Sorare GraphQL schema enums."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field


def utc_now() -> datetime:
    return datetime.now(UTC)


class Rarity(StrEnum):
    """Exact values from schema/schema.graphql `enum Rarity`."""

    COMMON = "common"
    CUSTOM_SERIES = "custom_series"
    LIMITED = "limited"
    RARE = "rare"
    SUPER_RARE = "super_rare"
    UNIQUE = "unique"


class Position(StrEnum):
    """Football positions from schema/schema.graphql `enum Position`."""

    GOALKEEPER = "Goalkeeper"
    DEFENDER = "Defender"
    MIDFIELDER = "Midfielder"
    FORWARD = "Forward"
    UNKNOWN = "Unknown"


class SupportedCurrency(StrEnum):
    """Exact values from schema/schema.graphql `enum SupportedCurrency`."""

    EUR = "EUR"
    GBP = "GBP"
    LAMPORT = "LAMPORT"
    USD = "USD"
    WEI = "WEI"


class CatalystType(StrEnum):
    INJURY_RETURN = "injury_return"
    INJURY_OUT = "injury_out"
    TRANSFER_RUMOR = "transfer_rumor"
    TRANSFER_CONFIRMED = "transfer_confirmed"
    LINEUP_STARTER = "lineup_starter"
    LINEUP_BENCHED = "lineup_benched"
    SUSPENSION = "suspension"
    MANAGER_PRAISE = "manager_praise"
    FIXTURE_RUN = "fixture_run"
    NEUTRAL = "neutral"


class NewsSignal(BaseModel):
    """Structured output produced by the AI/LLM context layer from external news."""

    signal_id: str = Field(default_factory=lambda: str(uuid4()))
    player_slug: str
    confidence: float = Field(ge=0.0, le=1.0)
    catalyst_type: CatalystType
    horizon_days: int = Field(ge=1, le=180)
    price_impact_pct: float = Field(default=0.0, ge=-0.50, le=0.50)
    score_impact_pts: float = Field(default=0.0, ge=-30.0, le=30.0)
    summary: str = Field(min_length=1, max_length=500)
    source_url: str = ""
    created_at: datetime = Field(default_factory=utc_now)


SECONDARY_DEAL_TYPE = "SINGLE_SALE_OFFER"
MAKER_FILL_DEAL_TYPE = "SINGLE_BUY_OFFER"
AMBIGUOUS_DEAL_TYPES = ("TokenOffer",)
PRIMARY_DEAL_TYPE = "TokenPrimaryOffer"


class SaleRecord(BaseModel):
    sale_id: str
    player_slug: str
    card_slug: str
    rarity: Rarity = Rarity.LIMITED
    price_eur: float = Field(gt=0)
    currency: SupportedCurrency = SupportedCurrency.EUR
    deal_type: str = ""  # raw deal.__typename; unknown types are not secondary
    in_season: bool | None = None
    sold_at: datetime


class MarketListing(BaseModel):
    listing_id: str  # TokenOffer.id or TokenAuction.id
    listing_type: Literal["single_sale_offer", "auction"]
    card_slug: str
    asset_id: str
    player_slug: str
    player_name: str
    club_slug: str = "unknown"
    league_slug: str = "unknown"
    position: Position = Position.UNKNOWN
    rarity: Rarity = Rarity.LIMITED
    season_year: int = 2026
    in_season: bool | None = True
    ask_price_eur: float = Field(gt=0)
    currency: SupportedCurrency = SupportedCurrency.EUR
    floor_price_eur: float = Field(gt=0)
    floor_listing_id: str | None = None
    end_date: datetime | None = None
    observed_at: datetime = Field(default_factory=utc_now)


class ValuationResult(BaseModel):
    card_slug: str
    player_slug: str
    ask_price_eur: float
    fair_value_eur: float
    median_sale_eur: float
    floor_price_eur: float
    news_adjustment_eur: float
    fee_eur: float
    fx_spread_eur: float
    liquidity_discount_eur: float
    net_expected_profit_eur: float
    expected_roi: float
    recent_sales_30d: int
    estimated_days_to_sell: float
    liquidity_score: float = Field(ge=0.0, le=1.0)
    competing_floor_eur: float = 0.0
    passed: bool
    rejection_reasons: list[str] = Field(default_factory=list)


class TradeAction(StrEnum):
    BUY_OFFER = "BUY_OFFER"
    BID_AUCTION = "BID_AUCTION"
    LIST_FOR_SALE = "LIST_FOR_SALE"
    CANCEL_OFFER = "CANCEL_OFFER"


class TradeIntent(BaseModel):
    """Structured order intent emitted by strategy/LLM — never contains keys or signatures."""

    intent_id: str = Field(default_factory=lambda: str(uuid4()))
    action: TradeAction
    card_slug: str
    asset_id: str = ""
    player_slug: str
    club_slug: str = "unknown"
    league_slug: str = "unknown"
    rarity: Rarity = Rarity.LIMITED
    price_eur: float = Field(gt=0)
    currency: SupportedCurrency = SupportedCurrency.EUR
    in_season: bool | None = True
    market_median_eur: float = Field(gt=0)
    market_floor_eur: float = Field(gt=0)
    expected_profit_eur: float = 0.0
    expected_roi: float = 0.0
    fee_eur: float = 0.0
    offer_id: str | None = None
    auction_id: str | None = None
    strategy: Literal["taker", "maker"] = "taker"
    position_id: str | None = None
    bought_with_discount_credits: bool = False
    sellable_after: datetime | None = None
    reason: str = Field(min_length=1, max_length=600)
    created_at: datetime = Field(default_factory=utc_now)


def is_maker_intent(intent: TradeIntent) -> bool:
    """Intrinsic maker detection: maker bids are passive bids not tied to an auction."""
    return intent.strategy == "maker" or (
        intent.action == TradeAction.BID_AUCTION and not intent.auction_id
    )


class ExitPlan(BaseModel):
    position_id: str
    card_slug: str
    player_slug: str
    action: Literal["LIST_FOR_SALE", "HOLD"]
    should_list: bool
    target_price_eur: float = Field(ge=0.0)
    median_sale_eur: float = Field(ge=0.0)
    floor_price_eur: float = Field(ge=0.0)
    min_safe_price_eur: float = Field(ge=0.0)
    reason: str
    sellable_after: datetime | None = None


class GuardrailDecision(BaseModel):
    allowed: bool
    mode: str
    requires_human_approval: bool = False
    reasons: list[str] = Field(default_factory=list)


class OwnedCard(BaseModel):
    card_slug: str
    asset_id: str
    player_slug: str
    player_name: str
    position: Position
    rarity: Rarity = Rarity.LIMITED
    club_slug: str = "unknown"
    league_slug: str = "unknown"
    age: int = 24
    season_year: int = 2026
    in_season: bool = True
    bonus_pct: float = 0.0  # XP + collection + season bonus (e.g. 0.05 = +5%)
    l5_avg: float = 50.0
    l15_avg: float = 50.0
    projected_score: float | None = None
    is_injured: bool = False
    is_suspended: bool = False
    has_fixture: bool = True
    cost_basis_eur: float = 0.0
    acquired_at: datetime = Field(default_factory=utc_now)


class CompetitionSpec(BaseModel):
    """Normalized So5Leaderboard rules for optimization."""

    leaderboard_id: str
    slug: str
    display_name: str
    priority_weight: float = 1.0
    allowed_rarities: list[Rarity] = Field(default_factory=lambda: [Rarity.LIMITED])
    max_age: int | None = None  # e.g., 23 for U23
    allowed_leagues: list[str] = Field(default_factory=list)  # empty = any league
    require_in_season_count: int = 0
    max_same_club: int | None = None
    score_cap_l15: float | None = None  # e.g. 240 / 260 cap
    positions: list[Position] = Field(
        default_factory=lambda: [
            Position.GOALKEEPER,
            Position.DEFENDER,
            Position.MIDFIELDER,
            Position.FORWARD,
        ]
    )
    extra_slot_positions: list[Position] = Field(
        default_factory=lambda: [Position.DEFENDER, Position.MIDFIELDER, Position.FORWARD]
    )


class OptimizedLineup(BaseModel):
    leaderboard_id: str
    leaderboard_slug: str
    display_name: str
    card_slugs: list[str]
    captain_slug: str
    expected_score: float
    card_breakdown: list[dict[str, object]] = Field(default_factory=list)


class SquadGapRecommendation(BaseModel):
    leaderboard_slug: str
    replaced_card_slug: str | None
    candidate_card_slug: str
    candidate_player_slug: str
    candidate_position: Position
    ask_price_eur: float
    score_gain: float
    score_gain_per_eur: float
    notes: str
