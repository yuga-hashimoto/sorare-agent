"""High-level operational sync, settlement, lineup-check, and human-approval services."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from sorare_agent.api.graphql_client import SorareGraphQLClient
from sorare_agent.api.queries import (
    LIVE_SINGLE_SALE_OFFERS_QUERY,
    MY_OWNED_CARDS_QUERY,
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


async def sync_player_prices(
    client: SorareGraphQLClient,
    db: Database,
    player_slugs: list[str],
    rarity: Rarity = Rarity.LIMITED,
    limit_per_player: int = 20,
) -> dict[str, int]:
    """Fetch recent sales via PLAYER_TOKEN_PRICES_QUERY and persist into market_sales."""
    synced = 0
    errors = 0
    for slug in dict.fromkeys(s for s in player_slugs if s and s != "unknown"):
        try:
            data = await client.execute(
                PLAYER_TOKEN_PRICES_QUERY,
                {"playerSlug": slug, "rarity": rarity.value, "first": limit_per_player},
            )
            prices = (data.get("tokens") or {}).get("tokenPrices") or []
            for tp in prices:
                amounts = tp.get("amounts") or {}
                eur_cents = amounts.get("eurCents")
                if not eur_cents:
                    continue
                card = tp.get("card") or {}
                sold_at_raw = tp.get("date")
                sold_at = datetime.fromisoformat(sold_at_raw.replace("Z", "+00:00")) if sold_at_raw else utc_now()
                db.record_sale(
                    SaleRecord(
                        sale_id=str(tp["id"]),
                        player_slug=slug,
                        card_slug=str(card.get("slug") or f"{slug}-{rarity.value}"),
                        rarity=rarity,
                        price_eur=float(eur_cents) / 100.0,
                        currency=SupportedCurrency.EUR,
                        sold_at=sold_at,
                    )
                )
                synced += 1
        except Exception:
            errors += 1
    return {"players_queried": len(set(player_slugs)), "sales_recorded": synced, "errors": errors}


async def sync_owned_squad_and_gameweek(
    client: SorareGraphQLClient,
    db: Database,
    rarity: Rarity = Rarity.LIMITED,
    max_pages: int = 10,
) -> dict[str, Any]:
    """Sync owned Football cards and upcoming So5 Gameweek leaderboards into SQLite."""
    owned_count = 0
    cursor: str | None = None
    for _ in range(max_pages):
        data = await client.execute(
            MY_OWNED_CARDS_QUERY,
            {"first": 25, "after": cursor, "rarities": [rarity.value]},
        )
        conn = (data.get("football") or {}).get("allCards") or {}
        nodes = conn.get("nodes") or []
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

        page_info = conn.get("pageInfo") or {}
        if not page_info.get("hasNextPage") or not page_info.get("endCursor"):
            break
        cursor = str(page_info["endCursor"])

    # Sync upcoming So5 leaderboards & Gameweek metadata
    lb_data = await client.execute(
        UPCOMING_SO5_LEADERBOARDS_QUERY,
        {"first": 20, "rarities": [rarity.value.upper()]},
    )
    lb_nodes = (lb_data.get("so5") or {}).get("upcomingLeaderboardsPaginated", {}).get("nodes") or []
    competitions: list[CompetitionSpec] = []
    seen_fixtures: set[str] = set()

    for lb in lb_nodes:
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
                slug=str(lb["slug"]),
                display_name=str(lb.get("displayName") or lb["slug"]),
                allowed_rarities=allowed_rarities,
                max_age=int(age_rule["max"]) if age_rule.get("max") is not None else None,
                allowed_leagues=leagues,
                max_same_club=int(same_club["max"]) if same_club.get("max") is not None else None,
                score_cap_l15=float(rules["sumOfAverageScores"]) if rules.get("sumOfAverageScores") else None,
            )
        )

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
    """Refresh market floors for open paper positions and run PaperBroker mark-to-market settlement."""
    open_positions = db.get_open_positions("paper")
    rarity = Rarity(config.rarity)
    floors: dict[str, float] = {}

    for pos in open_positions:
        slug = str(pos["player_slug"])
        if slug in floors:
            continue
        live_floor: float | None = None
        if client is not None:
            try:
                data = await client.execute(
                    LIVE_SINGLE_SALE_OFFERS_QUERY,
                    {"first": 10, "playerSlug": slug, "sport": config.sport},
                )
                nodes = (data.get("tokens") or {}).get("liveSingleSaleOffers", {}).get("nodes") or []
                prices: list[float] = []
                for n in nodes:
                    cards = (n.get("senderSide") or {}).get("anyCards") or []
                    if len(cards) == 1 and str(cards[0].get("rarityTyped", "")).lower() == rarity.value:
                        cents = ((n.get("receiverSide") or {}).get("amounts") or {}).get("eurCents")
                        if cents:
                            prices.append(float(cents) / 100.0)
                if prices:
                    live_floor = min(prices)
            except Exception:
                live_floor = None

        cached_floor = db.get_latest_floor(slug, rarity)
        floors[slug] = live_floor if live_floor is not None else (cached_floor or float(pos["current_floor_eur"]))

    closed = broker.mark_and_settle(floors)
    summary = broker.performance_summary()
    inventory = audit_inventory(config, db, mode="paper")
    return {
        "open_checked": len(open_positions),
        "floors_used": floors,
        "closed_events": closed,
        "performance_summary": summary,
        "inventory_alerts": inventory["alerts"],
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
    """Optimize GW lineups, compute +1 upgrade targets, optionally submit, and write report."""
    rarity = Rarity(config.rarity)
    owned = db.get_owned_cards(rarity)
    comps = competitions or [
        CompetitionSpec(
            leaderboard_id="limited-all-star",
            slug="limited-all-star",
            display_name="Limited All-Star",
            allowed_rarities=[rarity],
        )
    ]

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

    row = db.get_trade_intent(intent_id)
    if not row:
        return {"executed": False, "status": "not_found", "reasons": [f"TradeIntent '{intent_id}' not found"]}
    if row["status"] != "pending_approval":
        return {
            "executed": False,
            "status": "invalid_state",
            "reasons": [f"TradeIntent '{intent_id}' has status '{row['status']}', expected 'pending_approval'"],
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
