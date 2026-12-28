"""Shared market-evidence fetch helpers used by agents, scan, and cycle settlement."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sorare_agent.api.money import amount_to_eur, reference_currency
from sorare_agent.api.queries import (
    LIVE_SINGLE_SALE_OFFERS_QUERY,
    PLAYER_FLOOR_QUERY,
    PLAYER_TOKEN_PRICES_QUERY,
)
from sorare_agent.config import AgentConfig
from sorare_agent.models import (
    MarketListing,
    Rarity,
    SaleRecord,
    SupportedCurrency,
)
from sorare_agent.services.sync import parse_deal_type
from sorare_agent.storage.db import Database


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _parse_datetime(raw: Any, fallback: datetime) -> datetime:
    if not raw:
        return fallback
    try:
        parsed = datetime.fromisoformat(str(raw).strip())
    except ValueError:
        return fallback
    return _aware(parsed)


def _season_eligibility(in_season: bool) -> str:
    return "IN_SEASON" if in_season else "CLASSIC"


async def fetch_group_sales(
    client: Any,
    db: Database,
    *,
    player_slug: str,
    rarity: Rarity,
    in_season: bool,
    rates: dict[str, Any],
    lookback_days: float,
    now: datetime,
) -> list[dict[str, Any]]:
    from_iso = (now - timedelta(days=lookback_days)).isoformat()
    data = await client.execute(
        PLAYER_TOKEN_PRICES_QUERY,
        {
            "playerSlug": player_slug,
            "rarity": rarity.value,
            "seasonEligibility": _season_eligibility(in_season),
            "first": 20,
            "from": from_iso,
        },
    )
    db.record_market_fetch(player_slug, rarity, in_season, fetched_at=now, sales=True, floor=False)
    errors: list[dict[str, Any]] = []
    prices = (data.get("tokens") or {}).get("tokenPrices") or []
    for tp in prices:
        try:
            amounts = tp.get("amounts") or {}
            price_eur = amount_to_eur(amounts, rates)
            if price_eur is None:
                errors.append(
                    {
                        "player_slug": player_slug,
                        "sale_id": tp.get("id"),
                        "error": "amount not convertible",
                    }
                )
                continue
            card = tp.get("card") or {}
            raw_in_season = card.get("inSeasonEligible")
            sale_in_season = bool(raw_in_season) if raw_in_season is not None else in_season
            db.record_sale(
                SaleRecord(
                    sale_id=str(tp["id"]),
                    player_slug=player_slug,
                    card_slug=str(card.get("slug") or f"{player_slug}-{rarity.value}"),
                    rarity=rarity,
                    price_eur=price_eur,
                    currency=reference_currency(amounts) or SupportedCurrency.EUR,
                    deal_type=parse_deal_type(tp.get("deal") or {}),
                    in_season=sale_in_season,
                    sold_at=_parse_datetime(tp.get("date"), now),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            errors.append({"player_slug": player_slug, "sale_id": tp.get("id"), "error": str(exc)})
    return errors


async def fetch_group_floor(
    client: Any,
    db: Database,
    *,
    player_slug: str,
    rarity: Rarity,
    in_season: bool,
    rates: dict[str, Any],
    now: datetime,
) -> tuple[float | None, str | None]:
    data = await client.execute(
        PLAYER_FLOOR_QUERY,
        {"playerSlug": player_slug, "rarity": rarity.value, "inSeason": bool(in_season)},
    )
    db.record_market_fetch(player_slug, rarity, in_season, fetched_at=now, sales=False, floor=True)
    any_player = data.get("anyPlayer") or {}
    card = any_player.get("lowestPriceAnyCard") or {}
    offer = card.get("liveSingleSaleOffer") or {}
    amounts = (offer.get("receiverSide") or {}).get("amounts") or {}
    price_eur = amount_to_eur(amounts, rates)
    if price_eur is None:
        return None, None
    raw_season = card.get("inSeasonEligible")
    season_class = bool(raw_season) if raw_season is not None else bool(in_season)
    card_slug = str(card.get("slug") or "")
    listing_id = str(offer["id"]) if offer.get("id") else None
    db.record_floor_snapshot(
        player_slug=player_slug,
        rarity=rarity,
        in_season=season_class,
        floor_price_eur=price_eur,
        card_slug=card_slug,
        listing_id=listing_id,
        currency=reference_currency(amounts) or SupportedCurrency.EUR,
        observed_at=now,
    )
    return price_eur, listing_id


def parse_offer_node(
    node: dict[str, Any],
    *,
    rarity: Rarity,
    rates: dict[str, Any],
    observed_at: datetime,
) -> tuple[MarketListing | None, str | None]:
    cards = (node.get("senderSide") or {}).get("anyCards") or []
    if len(cards) != 1:
        return None, None
    card = cards[0]
    if str(card.get("rarityTyped", "")).lower() != rarity.value:
        return None, None
    amounts = (node.get("receiverSide") or {}).get("amounts") or {}
    price_eur = amount_to_eur(amounts, rates)
    if price_eur is None:
        return None, "amount not convertible to EUR"
    player = card.get("anyPlayer") or {}
    team = card.get("anyTeam") or {}
    player_slug = str(player.get("slug") or "unknown")
    raw_in_season = card.get("inSeasonEligible")
    in_season = bool(raw_in_season) if raw_in_season is not None else True
    listing = MarketListing(
        listing_id=str(node["id"]),
        listing_type="single_sale_offer",
        card_slug=str(card["slug"]),
        asset_id=str(card.get("assetId") or ""),
        player_slug=player_slug,
        player_name=str(player.get("displayName") or player_slug),
        club_slug=str(team.get("slug") or "unknown"),
        league_slug="unknown",
        rarity=rarity,
        season_year=int(card.get("seasonYear") or 2026),
        in_season=in_season,
        ask_price_eur=price_eur,
        currency=reference_currency(amounts) or SupportedCurrency.EUR,
        floor_price_eur=price_eur,
        observed_at=observed_at,
    )
    return listing, None


async def fetch_rival_floor(
    client: Any,
    db: Database,
    config: AgentConfig,
    *,
    player_slug: str,
    rarity: Rarity,
    in_season: bool,
    rates: dict[str, Any] | None = None,
    exclude_listing_id: str | None = None,
    now: datetime,
) -> float | None:
    """Fetch that player's live listings and return cheapest same-season rival ask."""
    rates_map = rates or {}
    page_size = config.scan_page_size
    offer_page_size = getattr(client, "offer_page_size", None)
    if callable(offer_page_size):
        try:
            page_size = int(offer_page_size(page_size))
        except (TypeError, ValueError):
            page_size = config.scan_page_size
    cursor: str | None = None
    cheapest: float | None = None
    for _ in range(config.scan_max_pages):
        variables: dict[str, Any] = {
            "first": max(1, page_size),
            "sport": config.sport,
            "playerSlug": player_slug,
        }
        if cursor is not None:
            variables["after"] = cursor
        data = await client.execute(LIVE_SINGLE_SALE_OFFERS_QUERY, variables)
        page = (data.get("tokens") or {}).get("liveSingleSaleOffers") or {}
        for node in page.get("nodes") or []:
            listing, _err = parse_offer_node(
                node, rarity=rarity, rates=rates_map, observed_at=now
            )
            if listing is None:
                continue
            if listing.player_slug != player_slug or bool(listing.in_season) != bool(in_season):
                continue
            if exclude_listing_id is not None and listing.listing_id == exclude_listing_id:
                continue
            db.record_listing(listing)
            if cheapest is None or listing.ask_price_eur < cheapest:
                cheapest = listing.ask_price_eur
        page_info = page.get("pageInfo") or {}
        if not page_info.get("hasNextPage") or not page_info.get("endCursor"):
            break
        cursor = str(page_info["endCursor"])
    return cheapest
