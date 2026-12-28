"""Tests for multi-competition MILP lineup optimizer and +1 card upgrade gap analyzer."""

from __future__ import annotations

from sorare_agent.gameplay.optimizer import find_upgrade_targets, optimize_lineups
from sorare_agent.models import (
    CompetitionSpec,
    MarketListing,
    OwnedCard,
    Position,
    Rarity,
)


def _card(
    slug: str,
    pos: Position,
    score: float,
    *,
    rarity: Rarity = Rarity.LIMITED,
    age: int = 24,
    club: str = "club-a",
    league: str = "laliga",
    in_season: bool = True,
    injured: bool = False,
) -> OwnedCard:
    return OwnedCard(
        card_slug=slug,
        asset_id=f"asset-{slug}",
        player_slug=f"player-{slug}",
        player_name=slug.upper(),
        position=pos,
        rarity=rarity,
        age=age,
        club_slug=club,
        league_slug=league,
        in_season=in_season,
        l5_avg=score,
        l15_avg=score,
        projected_score=score,
        is_injured=injured,
    )


def test_multi_competition_no_duplicate_cards_and_u23_constraint() -> None:
    # 10 cards: 5 eligible for U23 (age <= 23) + 5 senior cards
    cards = [
        _card("gk-u23", Position.GOALKEEPER, 60, age=21, club="c1"),
        _card("def-u23", Position.DEFENDER, 58, age=22, club="c2"),
        _card("mid-u23", Position.MIDFIELDER, 65, age=20, club="c3"),
        _card("fwd-u23", Position.FORWARD, 62, age=21, club="c4"),
        _card("ext-u23", Position.MIDFIELDER, 57, age=22, club="c5"),
        _card("gk-sr", Position.GOALKEEPER, 68, age=29, club="c6"),
        _card("def-sr", Position.DEFENDER, 66, age=28, club="c7"),
        _card("mid-sr", Position.MIDFIELDER, 70, age=27, club="c8"),
        _card("fwd-sr", Position.FORWARD, 72, age=26, club="c9"),
        _card("ext-sr", Position.FORWARD, 64, age=30, club="c10"),
        # Injured high-scorer must NOT be selected
        _card("fwd-inj", Position.FORWARD, 95, age=21, club="c11", injured=True),
        # Rare card must NOT enter Limited-only competition
        _card("mid-rare", Position.MIDFIELDER, 99, rarity=Rarity.RARE, age=21, club="c12"),
    ]

    comps = [
        CompetitionSpec(
            leaderboard_id="lb-u23",
            slug="limited-u23",
            display_name="Limited U23",
            allowed_rarities=[Rarity.LIMITED],
            max_age=23,
        ),
        CompetitionSpec(
            leaderboard_id="lb-allstar",
            slug="limited-allstar",
            display_name="Limited All-Star",
            allowed_rarities=[Rarity.LIMITED],
        ),
    ]

    lineups = optimize_lineups(cards, comps)
    assert len(lineups) == 2

    all_used = [slug for lu in lineups for slug in lu.card_slugs]
    # Zero duplicate card assignments across competitions
    assert len(all_used) == len(set(all_used)) == 10
    assert "fwd-inj" not in all_used
    assert "mid-rare" not in all_used

    u23_lu = next(lu for lu in lineups if lu.leaderboard_slug == "limited-u23")
    card_map = {c.card_slug: c for c in cards}
    assert all(card_map[s].age <= 23 for s in u23_lu.card_slugs)
    # Highest scorer in U23 (mid-u23 = 65) should be captain
    assert u23_lu.captain_slug == "mid-u23"


def test_score_cap_and_same_club_limit_enforced() -> None:
    cards = [
        _card("gk-1", Position.GOALKEEPER, 50, club="arsenal"),
        _card("def-1", Position.DEFENDER, 50, club="arsenal"),
        _card("mid-1", Position.MIDFIELDER, 50, club="arsenal"),
        _card("mid-2", Position.MIDFIELDER, 45, club="chelsea"),
        _card("fwd-1", Position.FORWARD, 55, club="liverpool"),
        _card("ext-1", Position.DEFENDER, 40, club="brighton"),
    ]
    comp = CompetitionSpec(
        leaderboard_id="lb-cap240",
        slug="limited-cap-240",
        display_name="Limited Cap 240",
        allowed_rarities=[Rarity.LIMITED],
        max_same_club=2,
        score_cap_l15=240.0,
    )
    lineups = optimize_lineups(cards, [comp])
    assert len(lineups) == 1
    chosen = {c.card_slug: c for c in cards if c.card_slug in lineups[0].card_slugs}
    assert sum(1 for c in chosen.values() if c.club_slug == "arsenal") <= 2
    assert sum(c.l15_avg for c in chosen.values()) <= 240.0


def test_find_upgrade_targets_identifies_best_missing_slot_purchase() -> None:
    # Squad has weak EXTRA slot (score 35)
    squad = [
        _card("gk-1", Position.GOALKEEPER, 58, club="c1"),
        _card("def-1", Position.DEFENDER, 57, club="c2"),
        _card("mid-1", Position.MIDFIELDER, 62, club="c3"),
        _card("fwd-1", Position.FORWARD, 60, club="c4"),
        _card("ext-weak", Position.MIDFIELDER, 35, club="c5"),
    ]
    comp = CompetitionSpec(leaderboard_id="lb-1", slug="limited-allstar", display_name="Limited All-Star")
    candidates = [
        (
            MarketListing(
                listing_id="offer-cheap",
                listing_type="single_sale_offer",
                card_slug="star-mid-1",
                asset_id="a-star",
                player_slug="star-mid",
                player_name="Star Mid",
                position=Position.MIDFIELDER,
                ask_price_eur=14.0,
                floor_price_eur=15.0,
            ),
            70.0,
        ),
        (
            MarketListing(
                listing_id="offer-too-expensive",
                listing_type="single_sale_offer",
                card_slug="mbappe-1",
                asset_id="a-mbappe",
                player_slug="mbappe",
                player_name="Mbappe",
                position=Position.FORWARD,
                ask_price_eur=45.0,  # exceeds €20 cap -> must be excluded
                floor_price_eur=45.0,
            ),
            85.0,
        ),
    ]
    recs = find_upgrade_targets(squad, [comp], candidates, max_trade_eur=20.0)
    assert len(recs) == 1
    assert recs[0].candidate_card_slug == "star-mid-1"
    assert recs[0].replaced_card_slug == "ext-weak"
    assert recs[0].score_gain > 30.0
