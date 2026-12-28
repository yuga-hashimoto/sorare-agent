"""Multi-competition So5 lineup optimizer (MILP via scipy.optimize.milp) & squad gap analyzer."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp  # type: ignore[import-untyped]

from sorare_agent.models import (
    CompetitionSpec,
    MarketListing,
    NewsSignal,
    OptimizedLineup,
    OwnedCard,
    Position,
    SquadGapRecommendation,
)

CAPTAIN_BONUS_MULTIPLIER = 0.20  # Standard +20% captain bonus on base expected score


def compute_expected_score(card: OwnedCard, signals: list[NewsSignal] | None = None) -> float:
    """Deterministic expected So5 score with fixture, injury, suspension, bonus, and news adjustments."""
    if card.is_injured or card.is_suspended or not card.has_fixture:
        return 0.0

    if card.projected_score is not None:
        base = 0.55 * card.projected_score + 0.25 * card.l5_avg + 0.20 * card.l15_avg
    else:
        base = 0.60 * card.l5_avg + 0.40 * card.l15_avg

    news_pts = 0.0
    for sig in signals or []:
        if sig.player_slug == card.player_slug:
            news_pts += sig.score_impact_pts * sig.confidence
    # Clamp news adjustment conservatively
    news_pts = max(-20.0, min(20.0, news_pts))

    adjusted = max(0.0, min(100.0, base + news_pts))
    return round(adjusted * (1.0 + max(0.0, card.bonus_pct)), 2)


def is_card_eligible(card: OwnedCard, comp: CompetitionSpec) -> bool:
    if card.rarity not in comp.allowed_rarities:
        return False
    if comp.max_age is not None and card.age > comp.max_age:
        return False
    if comp.allowed_leagues and card.league_slug not in comp.allowed_leagues:
        return False
    return card.position in set(comp.positions) | set(comp.extra_slot_positions)


def optimize_lineups(
    cards: list[OwnedCard],
    competitions: list[CompetitionSpec],
    signals: list[NewsSignal] | None = None,
) -> list[OptimizedLineup]:
    """Solve joint multi-competition lineup optimization using MILP.

    Guarantees:
    - Each owned card is assigned to AT MOST ONE competition and slot (zero duplicates).
    - Every entered competition fills all 5 slots (GK, DEF, MID, FWD, EXTRA outfield) or stays unentered.
    - Enforces rarity, max_age (U23), allowed_leagues, require_in_season_count, max_same_club, score_cap_l15.
    - Selects exactly 1 captain per entered competition (+20% score boost).
    """
    if not cards or not competitions:
        return []

    scores = [compute_expected_score(c, signals) for c in cards]
    n_cards = len(cards)
    n_comps = len(competitions)
    slots = [Position.GOALKEEPER, Position.DEFENDER, Position.MIDFIELDER, Position.FORWARD, "EXTRA"]

    # Decision variables:
    # 1) y[k] in {0,1}: whether competition k is entered (complete 5-card lineup)
    # 2) x[(i, k, s)] in {0,1}: card i assigned to competition k slot s
    # 3) cap[(i, k)] in {0,1}: card i is captain in competition k
    var_index: dict[tuple, int] = {}
    obj_coeffs: list[float] = []  # milp minimizes c^T z, so negate expected scores

    def add_var(key: tuple, weight: float) -> int:
        idx = len(obj_coeffs)
        var_index[key] = idx
        obj_coeffs.append(-weight)  # maximize weight
        return idx

    for k in range(n_comps):
        add_var(("y", k), 0.0)

    for i, card in enumerate(cards):
        if scores[i] <= 0.0:
            continue
        for k, comp in enumerate(competitions):
            if not is_card_eligible(card, comp):
                continue
            eligible_any_slot = False
            for s_idx, slot in enumerate(slots):
                if slot == "EXTRA":
                    slot_ok = card.position in comp.extra_slot_positions
                else:
                    slot_ok = card.position == slot
                if slot_ok:
                    add_var(("x", i, k, s_idx), scores[i] * comp.priority_weight)
                    eligible_any_slot = True
            if eligible_any_slot:
                add_var(("cap", i, k), scores[i] * CAPTAIN_BONUS_MULTIPLIER * comp.priority_weight)

    n_vars = len(obj_coeffs)
    if n_vars == n_comps:
        return []

    rows: list[np.ndarray] = []
    lb: list[float] = []
    ub: list[float] = []

    def add_constraint(coeffs: dict[int, float], low: float, high: float) -> None:
        if not coeffs:
            return
        row = np.zeros(n_vars, dtype=float)
        for idx, val in coeffs.items():
            row[idx] = val
        rows.append(row)
        lb.append(low)
        ub.append(high)

    # C1: Each card used at most once across ALL competitions & slots
    for i in range(n_cards):
        c: dict[int, float] = {}
        for k in range(n_comps):
            for s_idx in range(len(slots)):
                idx = var_index.get(("x", i, k, s_idx))
                if idx is not None:
                    c[idx] = 1.0
        add_constraint(c, 0.0, 1.0)

    # C2: Each player_slug used at most once inside the SAME competition (Sorare rule)
    cards_by_player: dict[str, list[int]] = defaultdict(list)
    for i, card in enumerate(cards):
        cards_by_player[card.player_slug].append(i)
    for k in range(n_comps):
        for p_cards in cards_by_player.values():
            if len(p_cards) <= 1:
                continue
            c = {}
            for i in p_cards:
                for s_idx in range(len(slots)):
                    idx = var_index.get(("x", i, k, s_idx))
                    if idx is not None:
                        c[idx] = 1.0
            add_constraint(c, 0.0, 1.0)

    # Per-competition constraints
    for k, comp in enumerate(competitions):
        y_idx = var_index[("y", k)]

        # C3: Each of the 5 slots must have sum(x) == y[k]
        for s_idx in range(len(slots)):
            c = {y_idx: -1.0}
            has_any = False
            for i in range(n_cards):
                idx = var_index.get(("x", i, k, s_idx))
                if idx is not None:
                    c[idx] = 1.0
                    has_any = True
            if not has_any:
                add_constraint({y_idx: 1.0}, 0.0, 0.0)
            else:
                add_constraint(c, 0.0, 0.0)

        # C4: Exactly 1 captain if entered: sum_i cap[i, k] == y[k], and cap[i, k] <= sum_s x[i, k, s]
        cap_sum: dict[int, float] = {y_idx: -1.0}
        for i in range(n_cards):
            cap_idx = var_index.get(("cap", i, k))
            if cap_idx is not None:
                cap_sum[cap_idx] = 1.0
                link: dict[int, float] = {cap_idx: 1.0}
                for s_idx in range(len(slots)):
                    x_idx = var_index.get(("x", i, k, s_idx))
                    if x_idx is not None:
                        link[x_idx] = -1.0
                add_constraint(link, -np.inf, 0.0)
        add_constraint(cap_sum, 0.0, 0.0)

        # C5: Minimum in-season cards requirement
        if comp.require_in_season_count > 0:
            c = {y_idx: -float(comp.require_in_season_count)}
            for i, card in enumerate(cards):
                if card.in_season:
                    for s_idx in range(len(slots)):
                        idx = var_index.get(("x", i, k, s_idx))
                        if idx is not None:
                            c[idx] = 1.0
            add_constraint(c, 0.0, np.inf)

        # C6: Max cards from same club
        if comp.max_same_club is not None:
            by_club: dict[str, list[int]] = defaultdict(list)
            for i, card in enumerate(cards):
                if card.club_slug != "unknown":
                    by_club[card.club_slug].append(i)
            for club_cards in by_club.values():
                c = {}
                for i in club_cards:
                    for s_idx in range(len(slots)):
                        idx = var_index.get(("x", i, k, s_idx))
                        if idx is not None:
                            c[idx] = 1.0
                add_constraint(c, 0.0, float(comp.max_same_club))

        # C7: L15 score cap (e.g. Cap 240 / Cap 260)
        if comp.score_cap_l15 is not None:
            c = {y_idx: -float(comp.score_cap_l15)}
            for i, card in enumerate(cards):
                for s_idx in range(len(slots)):
                    idx = var_index.get(("x", i, k, s_idx))
                    if idx is not None:
                        c[idx] = float(card.l15_avg)
            add_constraint(c, -np.inf, 0.0)

    A = np.vstack(rows) if rows else np.zeros((1, n_vars))
    constraints = LinearConstraint(A, lb, ub) if rows else None
    integrality = np.ones(n_vars, dtype=int)
    bounds = Bounds(np.zeros(n_vars), np.ones(n_vars))

    res = milp(c=np.array(obj_coeffs, dtype=float), integrality=integrality, bounds=bounds, constraints=constraints)
    if not res.success or res.x is None:
        return []

    sol = res.x
    results: list[OptimizedLineup] = []
    for k, comp in enumerate(competitions):
        if sol[var_index[("y", k)]] < 0.5:
            continue
        chosen_slugs: list[str] = []
        captain_slug = ""
        breakdown: list[dict[str, object]] = []
        total_score = 0.0

        for s_idx, slot in enumerate(slots):
            for i, card in enumerate(cards):
                x_idx = var_index.get(("x", i, k, s_idx))
                if x_idx is not None and sol[x_idx] > 0.5:
                    cap_idx = var_index.get(("cap", i, k))
                    is_cap = bool(cap_idx is not None and sol[cap_idx] > 0.5)
                    if is_cap:
                        captain_slug = card.card_slug
                    eff_score = round(scores[i] * (1.0 + (CAPTAIN_BONUS_MULTIPLIER if is_cap else 0.0)), 2)
                    total_score += eff_score
                    chosen_slugs.append(card.card_slug)
                    breakdown.append(
                        {
                            "slot": str(slot),
                            "card_slug": card.card_slug,
                            "player_slug": card.player_slug,
                            "player_name": card.player_name,
                            "position": card.position.value,
                            "captain": is_cap,
                            "expected_score": eff_score,
                        }
                    )
        results.append(
            OptimizedLineup(
                leaderboard_id=comp.leaderboard_id,
                leaderboard_slug=comp.slug,
                display_name=comp.display_name,
                card_slugs=chosen_slugs,
                captain_slug=captain_slug or (chosen_slugs[0] if chosen_slugs else ""),
                expected_score=round(total_score, 2),
                card_breakdown=breakdown,
            )
        )
    return results


def find_upgrade_targets(
    owned_cards: list[OwnedCard],
    competitions: list[CompetitionSpec],
    market_candidates: Iterable[tuple[MarketListing, float]],  # (listing, expected_l15_or_projected_score)
    max_trade_eur: float,
    signals: list[NewsSignal] | None = None,
    top_n: int = 5,
) -> list[SquadGapRecommendation]:
    """Simulate adding 1 market card within budget to find the highest marginal lineup score gain."""
    baseline = optimize_lineups(owned_cards, competitions, signals)
    baseline_total = sum(lu.expected_score for lu in baseline)
    baseline_by_comp = {lu.leaderboard_slug: set(lu.card_slugs) for lu in baseline}

    owned_slugs = {c.card_slug for c in owned_cards}
    recommendations: list[SquadGapRecommendation] = []

    for listing, proj_score in market_candidates:
        if listing.ask_price_eur > max_trade_eur or listing.card_slug in owned_slugs:
            continue
        hypothetical = OwnedCard(
            card_slug=listing.card_slug,
            asset_id=listing.asset_id,
            player_slug=listing.player_slug,
            player_name=listing.player_name,
            position=listing.position,
            rarity=listing.rarity,
            club_slug=listing.club_slug,
            league_slug=listing.league_slug,
            season_year=listing.season_year,
            in_season=True if listing.in_season is None else bool(listing.in_season),
            l5_avg=proj_score,
            l15_avg=proj_score,
            projected_score=proj_score,
        )
        new_lineups = optimize_lineups(owned_cards + [hypothetical], competitions, signals)
        new_total = sum(lu.expected_score for lu in new_lineups)
        gain = round(new_total - baseline_total, 2)
        if gain <= 1.0:
            continue

        # Identify target competition and replaced card (if any)
        target_comp = "multi"
        replaced: str | None = None
        for lu in new_lineups:
            if listing.card_slug in lu.card_slugs:
                target_comp = lu.leaderboard_slug
                prev_set = baseline_by_comp.get(lu.leaderboard_slug, set())
                dropped = prev_set - set(lu.card_slugs)
                replaced = next(iter(dropped)) if dropped else None
                break

        recommendations.append(
            SquadGapRecommendation(
                leaderboard_slug=target_comp,
                replaced_card_slug=replaced,
                candidate_card_slug=listing.card_slug,
                candidate_player_slug=listing.player_slug,
                candidate_position=listing.position,
                ask_price_eur=listing.ask_price_eur,
                score_gain=gain,
                score_gain_per_eur=round(gain / listing.ask_price_eur, 3),
                notes=f"+{gain:.1f} pts total across GW lineups for €{listing.ask_price_eur:.2f}",
            )
        )

    recommendations.sort(key=lambda r: (r.score_gain, r.score_gain_per_eur), reverse=True)
    return recommendations[:top_n]
