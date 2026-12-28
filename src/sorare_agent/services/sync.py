"""High-level operational sync, settlement, lineup-check, and human-approval services."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Any

from sorare_agent.api.graphql_client import SorareAPIError, SorareGraphQLClient
from sorare_agent.api.money import (
    amount_to_eur,
    extract_exchange_rates,
    reference_currency,
)
from sorare_agent.api.queries import (
    CONFIG_QUERY,
    MY_OWNED_CARDS_QUERY,
    PLAYER_FLOOR_QUERY,
    PLAYER_TOKEN_PRICES_QUERY,
    UPCOMING_SO5_LEADERBOARDS_QUERY,
)
from sorare_agent.config import AgentConfig
from sorare_agent.context.base import ContextProvider
from sorare_agent.context.rss_provider import classify_context_item
from sorare_agent.execution.executor import OrderExecutor
from sorare_agent.gameplay.optimizer import find_upgrade_targets, optimize_lineups
from sorare_agent.gameplay.submitter import LineupSubmitter
from sorare_agent.models import (
    CompetitionSpec,
    MarketListing,
    OwnedCard,
    Position,
    Rarity,
    SaleRecord,
    SupportedCurrency,
    TradeIntent,
    utc_now,
)
from sorare_agent.reporting.markdown import render_performance_report
from sorare_agent.reporting.notifier import LocalMarkdownNotifier, WebhookNotifier
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.safety.guardrails import HardGuardrails
from sorare_agent.storage.db import Database
from sorare_agent.trading.inventory import audit_inventory
from sorare_agent.trading.paper_broker import PaperBroker

logger = logging.getLogger(__name__)

SEASON_ELIGIBILITIES = ("IN_SEASON", "CLASSIC")
FOOTBALL_LEADERBOARD_PREFIX = "football-"
LEADERBOARD_MAX_PAGES = 10


def _parse_position(raw: str | None) -> Position:
    if not raw:
        return Position.UNKNOWN
    for pos in Position:
        if pos.value.lower() == raw.lower():
            return pos
    return Position.UNKNOWN


def _parse_rarity(raw: str | None, default: Rarity = Rarity.LIMITED) -> Rarity:
    if not raw:
        return default
    try:
        return Rarity(raw.lower())
    except ValueError:
        return default


def _parse_datetime(raw: Any) -> datetime:
    if not raw:
        return utc_now()
    text = str(raw).strip()
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=utc_now().tzinfo)


def _circuit_breaker_tripped(db: Database) -> bool:
    return int(db.get_circuit_breaker().get("tripped", 0)) == 1


async def fetch_exchange_rates(client: SorareGraphQLClient) -> dict[str, Any]:
    """Fetch and normalize config.exchangeRate.rates; returns {} on failure."""
    try:
        data = await client.execute(CONFIG_QUERY)
    except SorareAPIError as exc:
        logger.warning("Could not fetch exchange rates: %s", exc)
        return {}
    return extract_exchange_rates(data)


def parse_deal_type(deal: dict[str, Any] | None) -> str:
    """Extract the specific TokenOffer.type when present; keep legacy/ambiguous raw typename otherwise."""
    if not isinstance(deal, dict):
        return ""
    typename = str(deal.get("__typename") or "")
    if typename == "TokenOffer":
        offer_type = str(deal.get("type") or "").strip()
        return offer_type or "TokenOffer"
    return typename


async def fetch_market_parameters(
    client: SorareGraphQLClient,
) -> tuple[dict[str, Any], int | None]:
    """Fetch exchange rates and live marketFeeRateBasisPoints, falling back gracefully."""
    try:
        data = await client.execute(CONFIG_QUERY)
    except SorareAPIError as exc:
        logger.warning("Could not fetch market config: %s", exc)
        return {}, None
    rates = extract_exchange_rates(data)
    raw_fee = (data.get("config") or {}).get("marketFeeRateBasisPoints") if isinstance(data, dict) else None
    fee_bps: int | None = None
    if raw_fee is not None and not isinstance(raw_fee, bool):
        try:
            fee_bps = int(raw_fee)
        except (TypeError, ValueError):
            fee_bps = None
    return rates, fee_bps


async def fetch_player_floor(
    client: SorareGraphQLClient,
    db: Database,
    player_slug: str,
    rarity: Rarity,
    in_season: bool,
    rates: dict[str, Any] | None = None,
    *,
    record: bool = True,
) -> dict[str, Any] | None:
    """Fetch latest floor for (player, rarity, season class) via anyPlayer.lowestPriceAnyCard."""
    if _circuit_breaker_tripped(db):
        return None
    data = await client.execute(
        PLAYER_FLOOR_QUERY,
        {"playerSlug": player_slug, "rarity": rarity.value, "inSeason": bool(in_season)},
    )
    if record:
        db.record_market_fetch(
            player_slug, rarity, in_season, fetched_at=utc_now(), sales=False, floor=True
        )
    any_player = data.get("anyPlayer") or {}
    card = any_player.get("lowestPriceAnyCard") or {}
    offer = card.get("liveSingleSaleOffer") or {}
    amounts = (offer.get("receiverSide") or {}).get("amounts") or {}
    price_eur = amount_to_eur(amounts, rates)
    if price_eur is None:
        return None
    raw_season = card.get("inSeasonEligible")
    season_class = bool(raw_season) if raw_season is not None else bool(in_season)
    currency = reference_currency(amounts) or SupportedCurrency.EUR
    card_slug = str(card.get("slug") or "")
    listing_id = str(offer["id"]) if offer.get("id") else None
    if record:
        db.record_floor_snapshot(
            player_slug=player_slug,
            rarity=rarity,
            in_season=season_class,
            floor_price_eur=price_eur,
            card_slug=card_slug,
            listing_id=listing_id,
            currency=currency,
        )
    return {
        "price_eur": price_eur,
        "in_season": season_class,
        "card_slug": card_slug,
        "listing_id": listing_id,
        "currency": currency,
    }


async def sync_player_prices(
    client: SorareGraphQLClient,
    db: Database,
    player_slugs: list[str],
    rarity: Rarity = Rarity.LIMITED,
    limit_per_player: int = 20,
) -> dict[str, Any]:
    """Fetch recent secondary sales for both season classes and persist with deal type."""
    synced = 0
    errors = 0
    error_details: list[dict[str, Any]] = []
    rates, live_fee_bps = await fetch_market_parameters(client)
    if live_fee_bps is not None:
        db.set_market_fee_bps(live_fee_bps)
    from_iso = (utc_now() - timedelta(days=90)).isoformat()
    unique_slugs = list(dict.fromkeys(s for s in player_slugs if s and s != "unknown"))

    def record_error(detail: dict[str, Any]) -> None:
        nonlocal errors
        errors += 1
        error_details.append(detail)
        logger.warning("sync_player_prices error: %s", detail)

    stop = False
    for slug in unique_slugs:
        if stop or _circuit_breaker_tripped(db):
            break
        for season_eligibility in SEASON_ELIGIBILITIES:
            if _circuit_breaker_tripped(db):
                stop = True
                break
            try:
                data = await client.execute(
                    PLAYER_TOKEN_PRICES_QUERY,
                    {
                        "playerSlug": slug,
                        "rarity": rarity.value,
                        "seasonEligibility": season_eligibility,
                        "first": limit_per_player,
                        "from": from_iso,
                    },
                )
            except SorareAPIError as exc:
                record_error({"player_slug": slug, "season": season_eligibility, "error": str(exc)})
                if _circuit_breaker_tripped(db):
                    stop = True
                    break
                continue
            except (ValueError, TypeError) as exc:
                record_error({"player_slug": slug, "season": season_eligibility, "error": str(exc)})
                continue

            db.record_market_fetch(
                slug,
                rarity,
                season_eligibility == "IN_SEASON",
                fetched_at=utc_now(),
                sales=True,
                floor=False,
            )
            prices = (data.get("tokens") or {}).get("tokenPrices") or []
            for tp in prices:
                try:
                    amounts = tp.get("amounts") or {}
                    price_eur = amount_to_eur(amounts, rates)
                    if price_eur is None:
                        record_error(
                            {
                                "player_slug": slug,
                                "sale_id": tp.get("id"),
                                "error": "amount not convertible to EUR",
                            }
                        )
                        continue
                    card = tp.get("card") or {}
                    deal = tp.get("deal") or {}
                    deal_type = parse_deal_type(deal)
                    raw_in_season = card.get("inSeasonEligible")
                    in_season = (
                        bool(raw_in_season)
                        if raw_in_season is not None
                        else season_eligibility == "IN_SEASON"
                    )
                    currency = reference_currency(amounts) or SupportedCurrency.EUR
                    inserted = db.record_sale(
                        SaleRecord(
                            sale_id=str(tp["id"]),
                            player_slug=slug,
                            card_slug=str(card.get("slug") or f"{slug}-{rarity.value}"),
                            rarity=rarity,
                            price_eur=price_eur,
                            currency=currency,
                            deal_type=deal_type,
                            in_season=in_season,
                            sold_at=_parse_datetime(tp.get("date")),
                        )
                    )
                    if inserted:
                        synced += 1
                except (KeyError, TypeError, ValueError) as exc:
                    record_error({"player_slug": slug, "sale_id": tp.get("id"), "error": str(exc)})

    return {
        "players_queried": len(set(player_slugs)),
        "sales_recorded": synced,
        "errors": errors,
        "error_details": error_details,
    }


async def sync_owned_squad_and_gameweek(
    client: SorareGraphQLClient,
    db: Database,
    rarity: Rarity = Rarity.LIMITED,
    max_pages: int = 10,
) -> dict[str, Any]:
    """Sync owned Football cards and upcoming Football So5 leaderboards into SQLite."""
    owned_count = 0
    cursor: str | None = None
    for _ in range(max_pages):
        data = await client.execute(
            MY_OWNED_CARDS_QUERY,
            {"first": 25, "after": cursor, "rarities": [rarity.value]},
        )
        conn_data = (data.get("football") or {}).get("allCards") or {}
        nodes = conn_data.get("nodes") or []
        for node in nodes:
            if node.get("sealed"):
                continue
            player = node.get("player") or {}
            club = player.get("activeClub") or {}
            league = club.get("domesticLeague") or {}
            avg_score = float(player.get("averageScore") or 50.0)
            proj = player.get("nextClassicFixtureProjectedScore")
            power = float(node.get("power") or 1.0)
            bonus_pct = max(0.0, round(power - 1.0, 4)) if power >= 1.0 else 0.0
            card = OwnedCard(
                card_slug=str(node["slug"]),
                asset_id=str(node.get("assetId") or ""),
                player_slug=str(player.get("slug") or "unknown"),
                player_name=str(player.get("displayName") or node["slug"]),
                position=_parse_position(node.get("positionTyped")),
                rarity=_parse_rarity(node.get("rarityTyped"), rarity),
                club_slug=str(club.get("slug") or "unknown"),
                league_slug=str(league.get("slug") or "unknown"),
                age=int(player.get("age") or 24),
                season_year=int(node.get("seasonYear") or 2026),
                in_season=bool(node.get("inSeasonEligible", True)),
                bonus_pct=bonus_pct,
                l5_avg=avg_score,
                l15_avg=avg_score,
                projected_score=float(proj) if proj is not None else None,
                is_injured=bool(player.get("activeInjuries")),
                is_suspended=bool(player.get("activeSuspensions")),
                has_fixture=player.get("nextGame") is not None,
            )
            db.upsert_owned_card(card)
            owned_count += 1

        page_info = conn_data.get("pageInfo") or {}
        if not page_info.get("hasNextPage") or not page_info.get("endCursor"):
            break
        cursor = str(page_info["endCursor"])

    competitions: list[CompetitionSpec] = []
    seen_fixtures: set[str] = set()
    lb_cursor: str | None = None
    for _ in range(LEADERBOARD_MAX_PAGES):
        lb_data = await client.execute(
            UPCOMING_SO5_LEADERBOARDS_QUERY,
            {"first": 20, "after": lb_cursor, "rarities": [rarity.value.upper()]},
        )
        page = (lb_data.get("so5") or {}).get("upcomingLeaderboardsPaginated") or {}
        lb_nodes = page.get("nodes") or []
        for lb in lb_nodes:
            slug = str(lb.get("slug") or "")
            if not slug.startswith(FOOTBALL_LEADERBOARD_PREFIX):
                continue
            fixture = lb.get("so5Fixture") or {}
            f_slug = fixture.get("slug")
            if f_slug and f_slug not in seen_fixtures:
                seen_fixtures.add(f_slug)
                with db.connect() as conn:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO gameweeks (slug, game_week, start_date, end_date, cut_off_date, aasm_state, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(f_slug),
                            int(fixture.get("gameWeek") or 0),
                            str(fixture.get("startDate") or ""),
                            str(fixture.get("endDate") or ""),
                            str(fixture.get("cutOffDate") or lb.get("cutOffDate") or ""),
                            str(fixture.get("aasmState") or "opened"),
                            utc_now().isoformat(),
                        ),
                    )

            rules = lb.get("rules") or {}
            age_rule = rules.get("age") or {}
            same_club = rules.get("sameActiveClub") or {}
            leagues = [str(lg["slug"]) for lg in (rules.get("leagues") or []) if lg.get("slug")]
            raw_rarities = rules.get("rarities") or [rarity.value]
            allowed_rarities = [_parse_rarity(r, rarity) for r in raw_rarities]

            competitions.append(
                CompetitionSpec(
                    leaderboard_id=str(lb["id"]),
                    slug=slug,
                    display_name=str(lb.get("displayName") or slug),
                    allowed_rarities=allowed_rarities,
                    max_age=int(age_rule["max"]) if age_rule.get("max") is not None else None,
                    allowed_leagues=leagues,
                    max_same_club=int(same_club["max"]) if same_club.get("max") is not None else None,
                    score_cap_l15=float(rules["sumOfAverageScores"]) if rules.get("sumOfAverageScores") else None,
                )
            )
        page_info = page.get("pageInfo") or {}
        if not page_info.get("hasNextPage") or not page_info.get("endCursor"):
            break
        lb_cursor = str(page_info["endCursor"])

    if competitions:
        db.save_competitions(competitions)
    return {
        "owned_cards_synced": owned_count,
        "gameweeks_synced": len(seen_fixtures),
        "competitions": [c.model_dump() for c in competitions],
    }


async def sync_news_signals(
    provider: ContextProvider,
    db: Database,
    audit: AuditLogger,
    mode: str,
    player_slugs: list[str],
) -> dict[str, Any]:
    """Fetch external context items, classify conservatively, and store deduplicated signals."""
    items = await provider.fetch_context(player_slugs)
    recorded = 0
    signals_out: list[dict[str, Any]] = []
    for item in items:
        sig = classify_context_item(item)
        if sig is None:
            continue
        db.record_news_signal(sig)
        recorded += 1
        signals_out.append(sig.model_dump())

    if recorded:
        audit.log(
            "rss_news_signals_synced",
            mode,
            "sync_news",
            "recorded",
            {"fetched_items": len(items), "signals_recorded": recorded},
        )
    return {"fetched_items": len(items), "signals_recorded": recorded, "signals": signals_out}


async def settle_paper_positions(
    db: Database,
    broker: PaperBroker,
    config: AgentConfig,
    client: SorareGraphQLClient | None = None,
) -> dict[str, Any]:
    """Refresh paper floors keyed by (player, rarity, in_season) and mark-to-market."""
    open_positions = db.get_open_positions("paper")
    rarity = Rarity(config.rarity)
    floors: dict[Any, float] = {}
    errors: list[dict[str, Any]] = []
    rates: dict[str, Any] = {}
    fetch_enabled = client is not None
    if client is not None:
        rates = await fetch_exchange_rates(client)
        fetch_enabled = not _circuit_breaker_tripped(db)

    for pos in open_positions:
        slug = str(pos["player_slug"])
        pos_rarity = _parse_rarity(str(pos.get("rarity") or rarity.value), rarity)
        raw_season = pos.get("in_season")
        if raw_season is None:
            # Legacy unknown season rows are excluded from live/cached season floors
            floors[slug] = float(pos["current_floor_eur"])
            continue
        in_season = bool(raw_season)
        key = (slug, pos_rarity.value, in_season)
        if key in floors:
            continue
        live_floor: float | None = None
        if fetch_enabled and client is not None:
            try:
                info = await fetch_player_floor(client, db, slug, pos_rarity, in_season, rates)
                if info is not None:
                    live_floor = float(info["price_eur"])
            except SorareAPIError as exc:
                errors.append({"player_slug": slug, "in_season": in_season, "error": str(exc)})
                logger.warning("settle floor fetch error for %s (%s): %s", slug, in_season, exc)
                if _circuit_breaker_tripped(db):
                    fetch_enabled = False
            except (ValueError, TypeError, KeyError) as exc:
                errors.append({"player_slug": slug, "in_season": in_season, "error": str(exc)})
                logger.warning("settle floor parse error for %s (%s): %s", slug, in_season, exc)
        cached_floor = db.get_latest_floor(slug, pos_rarity, in_season)
        floors[key] = live_floor if live_floor is not None else (cached_floor or float(pos["current_floor_eur"]))

    closed = broker.mark_and_settle(floors)
    summary = broker.performance_summary()
    inventory = audit_inventory(config, db, mode="paper")
    floors_used = {
        (f"{key[0]}|{key[1]}|{int(key[2])}" if isinstance(key, tuple) else str(key)): value
        for key, value in floors.items()
    }
    return {
        "open_checked": len(open_positions),
        "floors_used": floors_used,
        "closed_events": closed,
        "performance_summary": summary,
        "inventory_alerts": inventory["alerts"],
        "errors": errors,
    }


async def run_lineup_check(
    config: AgentConfig,
    db: Database,
    guardrails: HardGuardrails,
    audit: AuditLogger,
    broker: PaperBroker,
    *,
    competitions: list[CompetitionSpec] | None = None,
    market_candidates: list[tuple[MarketListing, float]] | None = None,
    exec_client: SorareGraphQLClient | None = None,
    submit_live: bool = False,
    human_approved: bool = False,
    confirm_immediately: bool = False,
    notify_webhook: bool = False,
) -> dict[str, Any]:
    """Optimize GW lineups using stored competitions; report if none exist."""
    rarity = Rarity(config.rarity)
    owned = db.get_owned_cards(rarity)
    comps = competitions if competitions is not None else db.get_competitions()
    if not comps:
        message = "No synced competitions stored in SQLite; run 'sorare-agent sync-squad' first."
        return {
            "owned_cards": len(owned),
            "competitions": [],
            "lineups": [],
            "upgrades": [],
            "submission": {"submitted": False, "fallback": True, "mode": config.mode.value},
            "message": message,
            "reason": message,
            "report_path": None,
            "webhook": None,
        }

    all_signals = []
    for c in owned:
        all_signals.extend(db.get_active_signals(c.player_slug))

    lineups = optimize_lineups(owned, comps, all_signals)
    upgrades = (
        find_upgrade_targets(owned, comps, market_candidates, max_trade_eur=config.max_trade_eur, signals=all_signals)
        if market_candidates
        else []
    )

    submit_res: dict[str, Any] = {"submitted": False, "fallback": True, "mode": config.mode.value}
    if submit_live:
        submitter = LineupSubmitter(config, guardrails, audit, client=exec_client)
        submit_res = await submitter.submit_lineups(
            lineups,
            human_approved=human_approved,
            confirm_immediately=confirm_immediately,
        )

    summary = broker.performance_summary()
    inventory = audit_inventory(config, db)
    md = render_performance_report("gameweek_lineup_check", config, summary, inventory, lineups=lineups, upgrades=upgrades)
    report_path = await LocalMarkdownNotifier(config.reports_dir).send("lineup_check", md)

    webhook_status = None
    if notify_webhook and config.webhook_url:
        webhook_status = await WebhookNotifier(config.webhook_url, config.webhook_type).send(
            "Sorare Gameweek Lineup Check", md
        )

    return {
        "owned_cards": len(owned),
        "competitions": [c.slug for c in comps],
        "lineups": [lu.model_dump() for lu in lineups],
        "upgrades": [u.model_dump() for u in upgrades],
        "submission": submit_res,
        "report_path": report_path,
        "webhook": webhook_status,
    }


async def approve_pending_intent(
    intent_id: str,
    confirm_phrase: str,
    config: AgentConfig,
    db: Database,
    executor: OrderExecutor,
    audit: AuditLogger,
) -> dict[str, Any]:
    """Explicit human approval step for a staged MODE=approval TradeIntent."""
    expected = f"APPROVE:{intent_id}"
    if confirm_phrase.strip() != expected:
        return {
            "executed": False,
            "status": "rejected",
            "reasons": [f"Confirmation phrase mismatch; expected exact string '{expected}'"],
        }

    claim_outcome, row = db.claim_pending_intent(intent_id, config.pending_intent_ttl_minutes)
    if claim_outcome == "not_found":
        return {"executed": False, "status": "not_found", "reasons": [f"TradeIntent '{intent_id}' not found"]}
    if claim_outcome == "expired":
        return {"executed": False, "status": "expired", "reasons": [f"TradeIntent '{intent_id}' expired"]}
    if claim_outcome != "claimed" or row is None:
        status = str((row or {}).get("status", "unknown"))
        return {
            "executed": False,
            "status": "invalid_state",
            "reasons": [f"TradeIntent '{intent_id}' has status '{status}', expected 'pending_approval'"],
        }

    intent = TradeIntent.model_validate(json.loads(row["payload_json"]))
    audit.log(
        "human_approval_granted",
        config.mode.value,
        "human",
        "approved",
        {"intent_id": intent_id, "card_slug": intent.card_slug, "price_eur": intent.price_eur},
    )
    return await executor.process_intent(intent, human_approved=True, actor="human:approve")


def reconcile_unknown_order(
    order_id: str,
    outcome: str,
    config: AgentConfig,
    db: Database,
    audit: AuditLogger,
) -> dict[str, Any]:
    """Resolve a previously 'unknown' order from a manual human reconciliation."""
    order = db.get_order(order_id)
    if order is None:
        return {"resolved": False, "status": "not_found", "reasons": [f"Order '{order_id}' not found"]}
    target_exit: float | None = None
    current_floor: float | None = None
    asset_id = ""
    intent_row = db.get_trade_intent(str(order["intent_id"]))
    if intent_row:
        try:
            intent = TradeIntent.model_validate(json.loads(intent_row["payload_json"]))
            price = float(order["price_eur"])
            target_exit = max(intent.market_median_eur, price * 1.18)
            current_floor = intent.market_floor_eur
            asset_id = intent.asset_id
        except (ValueError, TypeError, KeyError):
            target_exit = None
            current_floor = None
    result = db.resolve_unknown_order(
        order_id,
        outcome,
        target_exit_eur=round(target_exit, 4) if target_exit is not None else None,
        current_floor_eur=current_floor,
        min_submitting_age_minutes=config.stuck_order_ttl_minutes,
        asset_id=asset_id,
    )
    if result.get("resolved"):
        audit.log(
            "unknown_order_reconciled",
            config.mode.value,
            "human",
            outcome,
            {"order_id": order_id, "result": result},
        )
    return result


reconcile_order = reconcile_unknown_order
