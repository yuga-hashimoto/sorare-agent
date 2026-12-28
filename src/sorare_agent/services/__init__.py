from sorare_agent.services.sync import (
    approve_pending_intent,
    fetch_exchange_rates,
    fetch_player_floor,
    reconcile_order,
    reconcile_unknown_order,
    run_lineup_check,
    settle_paper_positions,
    sync_news_signals,
    sync_owned_squad_and_gameweek,
    sync_player_prices,
)

__all__ = [
    "approve_pending_intent",
    "fetch_exchange_rates",
    "fetch_player_floor",
    "reconcile_order",
    "reconcile_unknown_order",
    "run_lineup_check",
    "run_scan_pipeline",
    "settle_paper_positions",
    "sync_news_signals",
    "sync_owned_squad_and_gameweek",
    "sync_player_prices",
]


def __getattr__(name: str):
    if name == "run_scan_pipeline":
        from sorare_agent.services.scan import run_scan_pipeline

        return run_scan_pipeline
    raise AttributeError(name)
