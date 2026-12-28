"""Operational CLI for Sorare agent scheduling, paper trading, sync, lineup checks, and approval."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

from sorare_agent.api.actioncable import ActionCableWatcher
from sorare_agent.api.graphql_client import SorareAPIError, SorareGraphQLClient
from sorare_agent.api.money import amount_to_eur, reference_currency
from sorare_agent.api.queries import (
    LIVE_SINGLE_SALE_OFFERS_QUERY,
    SUBSCRIPTION_ANY_CARD_UPDATED,
)
from sorare_agent.config import AgentConfig
from sorare_agent.context.base import parse_llm_signal_json
from sorare_agent.context.rss_provider import RSSContextProvider
from sorare_agent.execution.executor import OrderExecutor
from sorare_agent.gameplay.optimizer import find_upgrade_targets, optimize_lineups
from sorare_agent.models import (
    CatalystType,
    CompetitionSpec,
    MarketListing,
    NewsSignal,
    OwnedCard,
    Position,
    Rarity,
    SaleRecord,
    SupportedCurrency,
    utc_now,
)
from sorare_agent.reporting.markdown import render_performance_report
from sorare_agent.reporting.notifier import LocalMarkdownNotifier, WebhookNotifier
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.safety.guardrails import HardGuardrails
from sorare_agent.services.sync import (
    approve_pending_intent,
    fetch_exchange_rates,
    fetch_player_floor,
    reconcile_unknown_order,
    run_lineup_check,
    settle_paper_positions,
    sync_news_signals,
    sync_owned_squad_and_gameweek,
    sync_player_prices,
)
from sorare_agent.storage.db import Database
from sorare_agent.trading.inventory import audit_inventory
from sorare_agent.trading.paper_broker import PaperBroker
from sorare_agent.trading.valuation import build_buy_intent, evaluate_listing

logger = logging.getLogger(__name__)


def _stdin_is_tty() -> bool:
    isatty = getattr(sys.stdin, "isatty", None)
    return bool(isatty and isatty())


def _bootstrap(
    env_file: Path | None = None,
    *,
    with_exec_client: bool = False,
) -> tuple[AgentConfig, Database, AuditLogger, HardGuardrails, PaperBroker, OrderExecutor]:
    cfg = AgentConfig.from_env(env_file)
    db = Database(cfg.db_path)
    audit = AuditLogger(db, cfg.audit_log_path)
    guardrails = HardGuardrails(cfg, db, audit)
    broker = PaperBroker(cfg, db, guardrails, audit)
    exec_client = SorareGraphQLClient(cfg, db=db, use_exec_credentials=True) if with_exec_client else None
    executor = OrderExecutor(cfg, db, guardrails, audit, broker, exec_client=exec_client)
    unresolved = db.get_unresolved_orders()
    if unresolved:
        logger.warning(
            "Unresolved orders need reconciliation: %s",
            ", ".join(f"{o['order_id']}({o['status']})" for o in unresolved),
        )
    return cfg, db, audit, guardrails, broker, executor


def _collect_tracked_players(db: Database, cfg: AgentConfig, explicit_csv: str = "") -> list[str]:
    if explicit_csv.strip():
        return [s.strip() for s in explicit_csv.split(",") if s.strip()]
    slugs: list[str] = []
    for pos in db.get_open_positions(cfg.mode.value):
        slugs.append(str(pos["player_slug"]))
    for card in db.get_owned_cards(Rarity(cfg.rarity)):
        slugs.append(card.player_slug)
    return list(dict.fromkeys(slugs))


async def _cmd_scan(cfg: AgentConfig, db: Database, executor: OrderExecutor, limit: int) -> None:
    client = SorareGraphQLClient(cfg, db=db)
    rarity = Rarity(cfg.rarity)
    rates = await fetch_exchange_rates(client)
    page_size = client.offer_page_size(limit)
    data = await client.execute(LIVE_SINGLE_SALE_OFFERS_QUERY, {"first": page_size, "sport": cfg.sport})
    nodes = (data.get("tokens") or {}).get("liveSingleSaleOffers", {}).get("nodes") or []
    scanned = 0
    candidates = 0
    errors: list[dict[str, Any]] = []
    for node in nodes:
        cards = (node.get("senderSide") or {}).get("anyCards") or []
        if len(cards) != 1:
            continue
        card = cards[0]
        if str(card.get("rarityTyped", "")).lower() != cfg.rarity:
            continue
        amounts = (node.get("receiverSide") or {}).get("amounts") or {}
        price_eur = amount_to_eur(amounts, rates)
        if price_eur is None:
            errors.append({"listing_id": node.get("id"), "error": "amount not convertible to EUR"})
            continue
        player = card.get("anyPlayer") or {}
        team = card.get("anyTeam") or {}
        player_slug = str(player.get("slug") or "unknown")
        raw_in_season = card.get("inSeasonEligible")
        in_season = bool(raw_in_season) if raw_in_season is not None else True
        floor = db.get_latest_floor(player_slug, rarity, in_season)
        if floor is None:
            try:
                floor_info = await fetch_player_floor(client, db, player_slug, rarity, in_season, rates)
            except SorareAPIError as exc:
                logger.warning("Floor fetch failed for %s: %s", player_slug, exc)
                errors.append({"player_slug": player_slug, "error": str(exc)})
                floor_info = None
            if floor_info is not None:
                floor = float(floor_info["price_eur"])
        flow_floor = floor if floor is not None else price_eur
        currency = reference_currency(amounts) or SupportedCurrency.EUR
        listing = MarketListing(
            listing_id=str(node["id"]),
            listing_type="single_sale_offer",
            card_slug=str(card["slug"]),
            asset_id=str(card.get("assetId") or ""),
            player_slug=player_slug,
            player_name=str(player.get("displayName") or player_slug),
            club_slug=str(team.get("slug") or "unknown"),
            rarity=rarity,
            season_year=int(card.get("seasonYear") or 2026),
            in_season=in_season,
            ask_price_eur=price_eur,
            currency=currency,
            floor_price_eur=min(flow_floor, price_eur),
        )
        db.record_listing(listing)
        scanned += 1
        sales = db.get_recent_sales(player_slug, rarity, in_season=in_season, days=30)
        signals = db.get_active_signals(player_slug)
        val = evaluate_listing(listing, sales, cfg, signals)
        if val.passed:
            candidates += 1
            intent = build_buy_intent(
                listing,
                val,
                rationale=f"Automated scan passed EV filter (net +€{val.net_expected_profit_eur:.2f}, ROI {val.expected_roi:.1%})",
            )
            await executor.process_intent(intent, actor="cli:scan")
    print(
        json.dumps(
            {
                "scanned_limited": scanned,
                "passed_ev_candidates": candidates,
                "errors": errors,
                "mode": cfg.mode.value,
            },
            indent=2,
        )
    )


async def _cmd_watch(cfg: AgentConfig, db: Database, max_events: int | None) -> None:
    watcher = ActionCableWatcher(cfg, db)
    count = await watcher.subscribe_loop(
        subscription_query=SUBSCRIPTION_ANY_CARD_UPDATED,
        operation_name="OnAnyCardUpdated",
        variables={"rarities": [cfg.rarity], "sports": [cfg.sport]},
        max_events=max_events,
    )
    print(json.dumps({"watched_events": count, "kill_switch": cfg.is_kill_switch_active}, indent=2))


async def _cmd_report(cfg: AgentConfig, db: Database, broker: PaperBroker, period: str, notify_webhook: bool) -> None:
    summary = broker.performance_summary()
    inventory = audit_inventory(cfg, db)
    owned = db.get_owned_cards(Rarity(cfg.rarity))
    comps = db.get_competitions()
    lineups = optimize_lineups(owned, comps) if owned and comps else []
    md = render_performance_report(period, cfg, summary, inventory, lineups=lineups)
    local = LocalMarkdownNotifier(cfg.reports_dir)
    path = await local.send(f"{period}_report", md)
    result: dict[str, Any] = {"report_path": path, "summary": summary}
    if not comps:
        result["message"] = "No synced competitions stored; lineup optimization skipped."
    if notify_webhook and cfg.webhook_url:
        wh = WebhookNotifier(cfg.webhook_url, cfg.webhook_type)
        result["webhook"] = await wh.send(f"Sorare {period.title()} Report", md)
    print(json.dumps(result, indent=2))


async def _cmd_demo_dryrun(cfg: AgentConfig, db: Database, broker: PaperBroker, executor: OrderExecutor) -> None:
    """Run an end-to-end offline paper-trading + lineup optimization sample without real credentials."""
    now = utc_now()
    for idx, price in enumerate([16.5, 17.0, 16.0, 17.5, 16.8, 17.2, 16.4, 16.9]):
        db.record_sale(
            SaleRecord(
                sale_id=f"demo-sale-a-{idx}",
                player_slug="takefusa-kubo",
                card_slug=f"takefusa-kubo-2026-limited-{idx + 1}",
                rarity=Rarity.LIMITED,
                price_eur=price,
                currency=SupportedCurrency.EUR,
                deal_type="TokenOffer",
                in_season=True,
                sold_at=now - timedelta(days=idx + 1),
            )
        )
    for idx, price in enumerate([11.0, 10.5, 11.2, 10.8, 11.5, 10.9]):
        db.record_sale(
            SaleRecord(
                sale_id=f"demo-sale-b-{idx}",
                player_slug="kaoru-mitoma",
                card_slug=f"kaoru-mitoma-2026-limited-{idx + 1}",
                rarity=Rarity.LIMITED,
                price_eur=price,
                currency=SupportedCurrency.EUR,
                deal_type="TokenOffer",
                in_season=True,
                sold_at=now - timedelta(days=idx + 2),
            )
        )

    sig = NewsSignal(
        player_slug="takefusa-kubo",
        confidence=0.80,
        catalyst_type=CatalystType.LINEUP_STARTER,
        horizon_days=7,
        price_impact_pct=0.10,
        score_impact_pts=6.0,
        summary="Confirmed starter for favorable 3-match home run; rested midweek.",
        source_url="https://example.com/news/kubo",
    )
    db.record_news_signal(sig)

    listing = MarketListing(
        listing_id="SingleSaleOffer:demo-kubo-001",
        listing_type="single_sale_offer",
        card_slug="takefusa-kubo-2026-limited-123",
        asset_id="0xdemo123",
        player_slug="takefusa-kubo",
        player_name="Takefusa Kubo",
        club_slug="real-sociedad",
        league_slug="laliga",
        position=Position.MIDFIELDER,
        rarity=Rarity.LIMITED,
        ask_price_eur=12.50,
        floor_price_eur=15.80,
    )
    db.record_listing(listing)

    val = evaluate_listing(
        listing,
        db.get_recent_sales("takefusa-kubo", Rarity.LIMITED, in_season=True),
        cfg,
        db.get_active_signals("takefusa-kubo"),
    )
    buy_res: dict[str, Any] = {"executed": False}
    if val.passed:
        intent = build_buy_intent(listing, val, "Demo swing buy: under floor + starter catalyst")
        buy_res = await executor.process_intent(intent, actor="cli:demo-dryrun")

    closed = broker.mark_and_settle({"takefusa-kubo": 18.20}, as_of=now + timedelta(days=4))

    squad = [
        OwnedCard(card_slug="gk-1", asset_id="a1", player_slug="gk-one", player_name="Zion Suzuki", position=Position.GOALKEEPER, club_slug="parma", league_slug="serie-a", age=23, l5_avg=58, l15_avg=55, bonus_pct=0.05),
        OwnedCard(card_slug="def-1", asset_id="a2", player_slug="def-one", player_name="Ko Itakura", position=Position.DEFENDER, club_slug="gladbach", league_slug="bundesliga", age=27, l5_avg=56, l15_avg=54, bonus_pct=0.05),
        OwnedCard(card_slug="mid-1", asset_id="a3", player_slug="mid-one", player_name="Wataru Endo", position=Position.MIDFIELDER, club_slug="liverpool", league_slug="premier-league", age=31, l5_avg=52, l15_avg=51, bonus_pct=0.05),
        OwnedCard(card_slug="fwd-1", asset_id="a4", player_slug="fwd-one", player_name="Ayase Ueda", position=Position.FORWARD, club_slug="feyenoord", league_slug="eredivisie", age=26, l5_avg=60, l15_avg=57, bonus_pct=0.05),
        OwnedCard(card_slug="ext-1", asset_id="a5", player_slug="ext-one", player_name="Ao Tanaka", position=Position.MIDFIELDER, club_slug="leeds", league_slug="championship", age=26, l5_avg=44, l15_avg=45, bonus_pct=0.05),
    ]
    for c in squad:
        db.upsert_owned_card(c)

    comps = [
        CompetitionSpec(
            leaderboard_id="lb-limited-allstar",
            slug="limited-all-star",
            display_name="Limited All-Star",
            allowed_rarities=[Rarity.LIMITED],
        )
    ]
    lineups = optimize_lineups(squad, comps, [sig])
    upgrades = find_upgrade_targets(squad, comps, [(listing, 66.0)], max_trade_eur=cfg.max_trade_eur, signals=[sig])

    summary = broker.performance_summary()
    inventory = audit_inventory(cfg, db)
    md = render_performance_report("demo_dryrun", cfg, summary, inventory, lineups=lineups, upgrades=upgrades)
    report_path = await LocalMarkdownNotifier(cfg.reports_dir).send("demo_dryrun", md)

    print(
        json.dumps(
            {
                "valuation": val.model_dump(),
                "paper_buy": buy_res,
                "paper_settled": closed,
                "performance_summary": summary,
                "lineups": [lu.model_dump() for lu in lineups],
                "top_upgrades": [u.model_dump() for u in upgrades],
                "report_path": report_path,
            },
            indent=2,
            default=str,
        )
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sorare-agent", description="Sorare Football AI Agent CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Show mode, kill switch, circuit breaker, and daily risk stats")

    p_scan = sub.add_parser("scan", help="Scan live Single Sale Offers and evaluate EV")
    p_scan.add_argument("--limit", type=int, default=20)

    p_watch = sub.add_parser("watch", help="Run ActionCable real-time market watcher")
    p_watch.add_argument("--max-events", type=int, default=None)

    p_prices = sub.add_parser("sync-prices", help="Sync recent Sorare tokenPrices sales for tracked players")
    p_prices.add_argument("--players", default="", help="Comma-separated player slugs (defaults to owned + open positions)")
    p_prices.add_argument("--limit", type=int, default=20)

    sub.add_parser("sync-squad", help="Sync owned Football cards and upcoming So5 Gameweek leaderboards")

    p_news = sub.add_parser("sync-news", help="Fetch football RSS/Atom news and record baseline NewsSignals")
    p_news.add_argument("--players", default="", help="Comma-separated player slugs (defaults to owned + open positions)")
    p_news.add_argument("--feeds", default="", help="Comma-separated RSS/Atom URLs (defaults to SORARE_NEWS_FEEDS)")

    p_settle = sub.add_parser("paper-settle", help="Mark open paper positions to latest floor and settle exits")
    p_settle.add_argument("--offline", action="store_true", help="Use cached SQLite floors without calling Sorare API")

    p_lu = sub.add_parser("lineup-check", help="Optimize Gameweek lineups, check upgrades, and emit report")
    p_lu.add_argument("--submit-live", action="store_true", help="Attempt live So5 submission (blocked in MODE=paper)")
    p_lu.add_argument("--approved", action="store_true", help="Mark explicit human approval for MODE=approval submit")
    p_lu.add_argument("--confirm", action="store_true", help="Also call confirmSo5Lineups after draft creation")
    p_lu.add_argument("--webhook", action="store_true", help="Also push lineup report to configured Webhook")

    sub.add_parser("pending", help="List TradeIntents awaiting human approval in MODE=approval")

    p_app = sub.add_parser("approve", help="Approve and execute a staged MODE=approval TradeIntent (TTY prompt)")
    p_app.add_argument("intent_id", help="TradeIntent ID to approve")

    p_rec = sub.add_parser("reconcile", help="Resolve an 'unknown' order after manual reconciliation (TTY only)")
    p_rec.add_argument("order_id", help="Unknown order ID to resolve")
    p_rec.add_argument("--outcome", required=True, choices=["filled", "failed"])

    p_rep = sub.add_parser("report", help="Generate daily or weekly Markdown report")
    p_rep.add_argument("period", choices=["daily", "weekly"])
    p_rep.add_argument("--webhook", action="store_true")

    p_sig = sub.add_parser("add-signal", help="Record a structured NewsSignal JSON into SQLite")
    p_sig.add_argument("--json", required=True, help="JSON string matching NewsSignal schema")

    p_stop = sub.add_parser("stop", help="Activate STOP kill switch immediately")
    p_stop.add_argument("--reason", default="Manual CLI stop")

    sub.add_parser("resume", help="Remove STOP kill switch and reset circuit breaker")
    sub.add_parser("demo-dryrun", help="Run full offline MODE=paper simulation & report sample")
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    approve_phrase = ""
    lineup_phrase = ""
    if args.command == "approve":
        if not _stdin_is_tty():
            print(
                json.dumps(
                    {
                        "executed": False,
                        "status": "rejected",
                        "reasons": ["approve requires an interactive TTY prompt (stdin is not a TTY)"],
                    },
                    indent=2,
                )
            )
            return
        expected = f"APPROVE:{args.intent_id}"
        approve_phrase = input(f"Type '{expected}' to approve TradeIntent {args.intent_id}: ")
    elif args.command == "reconcile":
        if not _stdin_is_tty():
            print(
                json.dumps(
                    {
                        "resolved": False,
                        "status": "rejected",
                        "reasons": ["reconcile requires an interactive TTY (stdin is not a TTY)"],
                    },
                    indent=2,
                )
            )
            return
    elif args.command == "lineup-check" and args.approved:
        if not _stdin_is_tty():
            print(
                json.dumps(
                    {
                        "executed": False,
                        "status": "rejected",
                        "reasons": ["--approved requires an interactive TTY confirmation prompt"],
                    },
                    indent=2,
                )
            )
            return
        lineup_phrase = input("Type 'APPROVE' to confirm live lineup submission: ")
        if lineup_phrase.strip().upper() not in {"APPROVE", "APPROVE_LIVE_LINEUP", "YES", "Y"}:
            print(
                json.dumps(
                    {
                        "executed": False,
                        "status": "rejected",
                        "reasons": ["Lineup approval phrase mismatch"],
                    },
                    indent=2,
                )
            )
            return

    need_exec = args.command in ("approve",) or (args.command == "lineup-check" and getattr(args, "submit_live", False))
    cfg, db, audit, guardrails, broker, executor = _bootstrap(with_exec_client=need_exec)

    if args.command == "status":
        print(
            json.dumps(
                {
                    "mode": cfg.mode.value,
                    "kill_switch_active": cfg.is_kill_switch_active,
                    "auto_double_lock_open": cfg.is_auto_double_locked_open,
                    "circuit_breaker": db.get_circuit_breaker(),
                    "daily_stats": db.get_daily_stats(cfg.mode.value),
                    "unresolved_orders": db.get_unresolved_orders(),
                },
                indent=2,
            )
        )
    elif args.command == "scan":
        asyncio.run(_cmd_scan(cfg, db, executor, args.limit))
    elif args.command == "watch":
        asyncio.run(_cmd_watch(cfg, db, args.max_events))
    elif args.command == "sync-prices":
        players = _collect_tracked_players(db, cfg, args.players)
        client = SorareGraphQLClient(cfg, db=db)
        res = asyncio.run(sync_player_prices(client, db, players, Rarity(cfg.rarity), args.limit))
        print(json.dumps(res, indent=2))
    elif args.command == "sync-squad":
        client = SorareGraphQLClient(cfg, db=db)
        res = asyncio.run(sync_owned_squad_and_gameweek(client, db, Rarity(cfg.rarity)))
        print(json.dumps(res, indent=2, default=str))
    elif args.command == "sync-news":
        players = _collect_tracked_players(db, cfg, args.players)
        feeds = [u.strip() for u in args.feeds.split(",") if u.strip()] if args.feeds else cfg.news_feed_urls
        provider = RSSContextProvider(feeds)
        res = asyncio.run(sync_news_signals(provider, db, audit, cfg.mode.value, players))
        print(json.dumps(res, indent=2, default=str))
    elif args.command == "paper-settle":
        settle_client: SorareGraphQLClient | None = None if args.offline else SorareGraphQLClient(cfg, db=db)
        res = asyncio.run(settle_paper_positions(db, broker, cfg, client=settle_client))
        print(json.dumps(res, indent=2, default=str))
    elif args.command == "lineup-check":
        human_approved = bool(args.approved and lineup_phrase.strip())
        res = asyncio.run(
            run_lineup_check(
                cfg,
                db,
                guardrails,
                audit,
                broker,
                exec_client=executor.exec_client,
                submit_live=args.submit_live,
                human_approved=human_approved,
                confirm_immediately=args.confirm,
                notify_webhook=args.webhook,
            )
        )
        print(json.dumps(res, indent=2, default=str))
    elif args.command == "pending":
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT intent_id, action, card_slug, player_slug, price_eur, expected_profit_eur, expected_roi, status, created_at "
                "FROM trade_intents WHERE status = 'pending_approval' ORDER BY created_at DESC LIMIT 25"
            ).fetchall()
        print(
            json.dumps(
                {
                    "mode": cfg.mode.value,
                    "pending": [dict(r) for r in rows],
                    "unresolved_orders": db.get_unresolved_orders(),
                },
                indent=2,
            )
        )
    elif args.command == "approve":
        res = asyncio.run(approve_pending_intent(args.intent_id, approve_phrase, cfg, db, executor, audit))
        print(json.dumps(res, indent=2, default=str))
    elif args.command == "reconcile":
        res = reconcile_unknown_order(args.order_id, args.outcome, cfg, db, audit)
        print(json.dumps(res, indent=2, default=str))
    elif args.command == "report":
        asyncio.run(_cmd_report(cfg, db, broker, args.period, args.webhook))
    elif args.command == "add-signal":
        sig = parse_llm_signal_json(args.json)
        db.record_news_signal(sig)
        audit.log("news_signal_added", cfg.mode.value, "cli", "recorded", sig.model_dump())
        print(sig.model_dump_json(indent=2))
    elif args.command == "stop":
        cfg.kill_switch_file.write_text(f"STOPPED: {args.reason}\n", encoding="utf-8")
        audit.log("kill_switch_triggered", cfg.mode.value, "cli", "stopped", {"reason": args.reason})
        print(f"Kill switch activated at {cfg.kill_switch_file}")
    elif args.command == "resume":
        if cfg.kill_switch_file.exists():
            cfg.kill_switch_file.unlink()
        db.reset_circuit_breaker()
        audit.log("kill_switch_cleared", cfg.mode.value, "cli", "resumed", {})
        print("Kill switch removed and circuit breaker reset.")
    elif args.command == "demo-dryrun":
        asyncio.run(_cmd_demo_dryrun(cfg, db, broker, executor))


if __name__ == "__main__":
    main()
