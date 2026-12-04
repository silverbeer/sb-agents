import pytest
from motd_fakes import board, leader_row, leaderboards, match, place, row

from motd_agent.scoring import (
    BOTH_PLACED,
    HEADLINE,
    HEADLINE_BOTH,
    OTHER,
    TOP3_VS_PLACED,
    FestForm,
    Leader,
    apply_leaderboards,
    build_placements,
    rank_slots,
    score,
    stage_kind,
)

NE, SE = "Northeast", "Southeast"


def order(*scored):
    return [s.match.id for s in sorted(scored, key=lambda s: s.sort_key)]


def test_top3_vs_top3_cross_conference_is_the_headline() -> None:
    cross = score(match(1, 10, 20), place(10, 2, "Mid-America"), place(20, 3, SE))
    same = score(match(2, 30, 40), place(30, 1, SE), place(40, 2, SE))  # same-conference clash
    unplaced = score(match(3, 50, 60), None, None)
    assert (cross.tier, same.tier, unplaced.tier) == (HEADLINE, BOTH_PLACED, OTHER)
    assert order(unplaced, same, cross) == [1, 2, 3]


def test_same_conference_name_in_another_league_is_another_conference() -> None:
    s = score(match(1, 10, 20), place(10, 1, NE), place(20, 1, NE, league="Academy"))
    assert s.tier == HEADLINE


def test_tiers_dominate_everything_inside_a_tier() -> None:
    # One top-3 team vs a placed team elsewhere, in a knockout with Northeast involved...
    one = score(
        match(1, 10, 20, stage="ad_cup", label="AD Cup", competition=True, round_=None),
        place(10, 1, NE),
        place(20, 9, SE),
    )
    # ...still loses to a showcase top-3 clash between two low-sample teams.
    clash = score(match(2, 30, 40), place(30, 3, "Frontier", played=2), place(40, 3, SE, played=2))
    assert (one.tier, clash.tier) == (TOP3_VS_PLACED, HEADLINE)
    assert order(one, clash) == [2, 1]


def test_lower_position_sum_wins_within_a_tier() -> None:
    a = score(match(1, 10, 20), place(10, 1, "Frontier"), place(20, 2, SE))
    b = score(match(2, 30, 40), place(30, 3, "Frontier"), place(40, 3, SE))
    assert order(b, a) == [1, 2]


def test_northeast_involvement_is_a_bonus() -> None:
    plain = score(match(1, 10, 20), place(10, 2, "Frontier"), place(20, 2, SE))
    ne = score(match(2, 30, 40), place(30, 2, "New England"), place(40, 2, SE))
    pathway = score(
        match(3, 50, 60),
        place(50, 2, "Northeast (Pro Player Pathway)", league="Academy"),
        place(60, 2, SE),
    )
    assert ne.score > plain.score and pathway.score > plain.score
    assert order(plain, ne) == [2, 1]


def test_low_sample_is_penalised() -> None:
    full = score(match(1, 10, 20), place(10, 2, "Frontier"), place(20, 2, SE))
    early = score(match(2, 30, 40), place(30, 2, "Frontier", played=3), place(40, 2, SE))
    assert early.score < full.score


def test_ties_break_on_combined_ppg_then_match_id() -> None:
    lo = score(match(5, 10, 20), place(10, 1, "Frontier", ppg=2.0), place(20, 1, SE, ppg=2.0))
    hi = score(match(9, 30, 40), place(30, 1, "Frontier", ppg=2.5), place(40, 1, SE, ppg=2.0))
    twin = score(match(4, 50, 60), place(50, 1, "Frontier", ppg=2.0), place(60, 1, SE, ppg=2.0))
    assert lo.score == hi.score == twin.score
    assert order(lo, hi, twin) == [9, 4, 5]


def test_stage_kinds() -> None:
    assert stage_kind(match(1, 1, 2)) == "showcase"
    assert stage_kind(
        match(1, 1, 2, stage="ad_cup", label="AD Cup", competition=True, round_="group_stage")
    ) == ("knockout")
    assert (
        stage_kind(match(1, 1, 2, stage="group_stage", label="Group Stage", round_="group_stage"))
        == "group"
    )
    assert (
        stage_kind(
            match(1, 1, 2, stage="quarterfinal", label="Quarterfinal", round_="quarterfinal")
        )
        == "knockout"
    )


def test_knockout_beats_group_beats_showcase_within_a_tier() -> None:
    p = (place(10, 2, "Frontier"), place(20, 2, SE))
    ko = score(match(1, 10, 20, stage="semifinal", label="Semifinal", round_="semifinal"), *p)
    grp = score(match(2, 10, 20, stage="group_stage", label="Group", round_="group_stage"), *p)
    show = score(match(3, 10, 20), *p)
    assert ko.score > grp.score > show.score


# --- attack vs defense ---------------------------------------------------------------


def test_best_attack_vs_best_defense_of_another_conference_is_a_headline() -> None:
    att = place(10, 6, NE, best_attack=True, gf_pm=2.33)
    dfn = place(20, 7, SE, best_defense=True, ga_pm=0.44)
    avd = score(match(1, 10, 20), att, dfn)
    clash = score(match(2, 30, 40), place(30, 1, "Frontier"), place(40, 1, SE))
    both = score(
        match(3, 50, 60),
        place(50, 3, NE, best_attack=True),
        place(60, 3, SE, best_defense=True),
    )
    assert (avd.tier, clash.tier, both.tier) == (HEADLINE, HEADLINE, HEADLINE_BOTH)
    assert order(avd, clash, both)[0] == 3


def test_attack_vs_defense_in_one_conference_is_not_a_headline() -> None:
    s = score(
        match(1, 10, 20),
        place(10, 6, NE, best_attack=True),
        place(20, 7, NE, best_defense=True),
    )
    assert s.tier == BOTH_PLACED


def test_titles_come_from_the_table_with_ties_and_a_sample_floor() -> None:
    confs = [{"id": 1, "name": NE, "league": "Homegrown"}]
    rows = [
        row(10, gf=3.0, ga=1.0),
        row(11, gf=3.0, ga=0.5),  # ties for attack, best defense
        row(12, played=3, gf=9.0, ga=0.0),  # too few games for either title
    ]
    p = build_placements(3, confs, {1: rows})
    assert [p[(3, t)].best_attack for t in (10, 11, 12)] == [True, True, False]
    assert [p[(3, t)].best_defense for t in (10, 11, 12)] == [False, True, False]
    assert p[(3, 12)].position == 3 and p[(3, 12)].table_size == 3


# --- Power Rating -------------------------------------------------------------------


def _confs():
    return [
        {"id": 1, "name": NE, "league": "Homegrown"},
        {"id": 2, "name": SE, "league": "Homegrown"},
    ]


def _tables():
    return {1: [row(10), row(11), row(12), row(13)], 2: [row(20), row(21), row(22), row(23)]}


def test_no_rating_run_scores_from_the_tables() -> None:
    p = build_placements(3, _confs(), _tables(), {"Homegrown": None})
    assert p[(3, 13)].position == 4 and p[(3, 13)].position_source == "table"
    assert p[(3, 13)].rating_norm is None


def run(teams, national=False):
    return {"publication": {"national": national}, "teams": teams}


def rated(team_id, conf, conf_rank, rating, **kw):
    return {
        "team_id": team_id,
        "team": f"Team {team_id}",
        "conference": conf,
        "conference_rank": conf_rank,
        "rating": rating,
        "mp": 8,
    } | kw


def test_conference_rank_from_the_rating_wins_over_the_table() -> None:
    r = run([rated(13, NE, 1, 1700), rated(10, NE, 4, 1500)])
    p = build_placements(3, _confs(), _tables(), {"Homegrown": r})
    assert (p[(3, 13)].position, p[(3, 13)].position_source) == (1, "rating")
    assert p[(3, 10)].position == 4
    assert p[(3, 13)].rating_norm == 1.0 and p[(3, 10)].rating_norm == 0.0


def test_a_rated_run_changes_the_order() -> None:
    def ranked(rankings):
        placements = build_placements(3, _confs(), _tables(), rankings)
        [slot] = rank_slots([match(1, 10, 22), match(2, 12, 20)], placements)
        return [s.match.id for s in slot.ranked]

    # Tables only: 1st vs 3rd (match 1) beats 3rd vs 1st only on match id; same score.
    assert ranked({}) == [1, 2]
    r = run(
        [
            rated(12, NE, 3, 1800),
            rated(20, SE, 1, 1750),
            rated(10, NE, 1, 1400),
            rated(22, SE, 3, 1400),
        ]
    )
    assert ranked({"Homegrown": r}) == [2, 1]


def test_no_titles_until_half_the_table_has_played_enough() -> None:
    # Florida U17 on 2026-12-01: 3 of 13 teams on 4+ games.
    confs = [{"id": 1, "name": "Florida", "league": "Homegrown"}]
    rows = [row(10 + i, gf=2.0, ga=0.5) for i in range(3)]
    rows += [row(20 + i, played=2, gf=1.0, ga=1.0) for i in range(10)]
    p = build_placements(3, confs, {1: rows})
    assert not any(x.best_attack or x.best_defense for x in p.values())


def test_lockdown_defense_must_concede_at_most_one_a_game() -> None:
    confs = [{"id": 1, "name": NE, "league": "Homegrown"}]
    leaky = [row(10, gf=3.0, ga=2.0), row(11, gf=2.0, ga=1.5)]
    p = build_placements(3, confs, {1: leaky})
    assert p[(3, 10)].best_attack  # the attack title still stands
    assert not any(x.best_defense for x in p.values())
    tight = [row(10, gf=3.0, ga=2.0), row(11, gf=2.0, ga=1.0)]
    assert build_placements(3, confs, {1: tight})[(3, 11)].best_defense


def test_leaderboards_keep_each_placed_teams_best_top10_rank() -> None:
    placed = {(3, t): place(t, 1, SE) for t in (10, 20, 30, 40, 50)}
    placed[(3, 60)] = place(60, 1, SE, league="Academy")
    body = leaderboards(
        board("ppg", [leader_row(10, 4, 2.5), leader_row(20, 10, 2.1), leader_row(30, 11, 2.0)]),
        board("ga_pg", [leader_row(10, 2, 0.5), leader_row(40, None, 0.2)]),  # 40: unranked
        board("gd_pg", [leader_row(10, 2, 1.8)]),  # ties ga_pg's 2nd: ga_pg comes first
        board("pts", [leader_row(50, 1, 40)]),  # totals are not cited
        board("gf_pg", [leader_row(60, 1, 3.0), leader_row(99, 2, 2.9)]),  # other league; unplaced
    )
    out = apply_leaderboards(placed, 3, "U17", "Homegrown", body)
    assert out[(3, 10)].leader == Leader("ga_pg", 2, 140, "U17", "Homegrown")
    assert out[(3, 20)].leader == Leader("ppg", 10, 140, "U17", "Homegrown")  # 10th: in
    assert out[(3, 30)].leader is None  # 11th: out
    assert out[(3, 40)].leader is None and out[(3, 50)].leader is None
    assert out[(3, 60)].leader is None and (3, 99) not in out


def test_a_leaderboard_rank_never_lifts_a_match_out_of_its_tier() -> None:
    lead = Leader("ppg", 1, 140, "U17", "Homegrown")
    plain = score(match(1, 10, 20), place(10, 1, NE), place(20, 1, SE))
    led = score(match(2, 30, 40), place(30, 1, NE, leader=lead), place(40, 1, SE, leader=lead))
    lower = score(match(3, 50, 60), place(50, 4, NE, leader=lead), place(60, 4, SE, leader=lead))
    assert order(plain, led) == [2, 1]  # a nudge within the tier
    assert lower.tier < plain.tier and order(lower, plain) == [1, 3]


# --- SB-1998: knockout round depth and Fest form -----------------------------------

AD = {"stage": "ad_cup", "label": "AD Cup", "competition": True}


def fest(w: int, d: int, l: int, gf: int, ga: int) -> FestForm:  # noqa: E741
    raw = {
        "mp": w + d + l,
        "w": w,
        "d": d,
        "l": l,
        "gf": gf,
        "ga": ga,
        "gd": gf - ga,
        "pts": 3 * w + d,
        "ppg": round((3 * w + d) / (w + d + l), 2),
        "unbeaten": l == 0,
        "clean_sheets": 0,
        "last": ["W"] * w,
    }
    f = FestForm.from_api(raw)
    assert f is not None
    return f


HOT, WARM, COLD = fest(3, 0, 0, 9, 1), fest(2, 0, 1, 5, 3), fest(0, 1, 2, 1, 6)


def test_later_rounds_rank_higher() -> None:
    rounds = ["round_of_32", "round_of_16", "quarterfinal", "third_place", "semifinal"]
    scored = [
        score(
            match(i, 10 * i, 10 * i + 1, round_=r, **AD),
            place(10 * i, 2, NE),
            place(10 * i + 1, 2, SE),
        )
        for i, r in enumerate(rounds, 1)
    ]
    assert order(*scored) == [5, 4, 3, 2, 1]
    group = score(
        match(9, 90, 91, round_="group_stage", stage="group", label="Group"),
        place(90, 2, NE),
        place(91, 2, SE),
    )
    assert scored[1].score > group.score


def test_a_semifinal_beats_an_earlier_round_a_tier_up() -> None:
    sf = score(match(1, 10, 20, round_="semifinal", **AD), place(10, 5, NE), place(20, 5, SE))
    r16 = score(match(2, 30, 40, round_="round_of_16", **AD), place(30, 3, NE), place(40, 6, SE))
    assert (sf.tier, r16.tier) == (BOTH_PLACED, TOP3_VS_PLACED)
    assert order(r16, sf) == [1, 2]


def test_round_is_a_boost_not_an_override() -> None:
    """A QF between two in-form teams beats an R16 between two cold ones."""
    qf = score(
        match(1, 10, 20, round_="quarterfinal", **AD), place(10, 5, NE), place(20, 5, SE), HOT, WARM
    )
    sf_cold = score(
        match(2, 30, 40, round_="semifinal", **AD), place(30, 5, NE), place(40, 5, SE), COLD, COLD
    )
    assert order(sf_cold, qf) == [1, 2]


def test_both_in_form_beats_one_in_form_beats_none() -> None:
    m = lambda i: match(i, 10 * i, 10 * i + 1, round_="round_of_16", **AD)  # noqa: E731
    h = lambda i: place(10 * i, 4, NE)  # noqa: E731
    a = lambda i: place(10 * i + 1, 4, SE)  # noqa: E731
    both = score(m(1), h(1), a(1), HOT, WARM)
    one = score(m(2), h(2), a(2), HOT, COLD)
    lone = score(m(3), h(3), a(3), HOT, None)
    none = score(m(4), h(4), a(4), COLD, COLD)
    assert order(none, lone, one, both)[0] == 1
    assert both.score - one.score > one.score - none.score


def test_unknown_form_is_neither_strong_nor_weak() -> None:
    m = match(1, 10, 20, round_="round_of_16", **AD)
    unknown = score(m, place(10, 4, NE), place(20, 4, SE), None, None)
    plain = score(m, place(10, 4, NE), place(20, 4, SE))
    assert unknown.score == plain.score


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {},
        {"mp": 0, "w": 0, "d": 0, "l": 0, "gf": 0, "ga": 0, "gd": 0, "ppg": 0.0, "unbeaten": True},
        {"mp": "x"},
        "3-0-0",
    ],
)
def test_no_finished_fest_match_is_no_form(raw) -> None:
    assert FestForm.from_api(raw) is None


def test_strong_is_unbeaten_or_two_ppg_or_big_gd() -> None:
    assert fest(0, 1, 0, 0, 0).strong  # one draw: unbeaten
    assert fest(2, 0, 1, 4, 3).strong  # 2.0 PPG
    assert fest(1, 0, 2, 7, 3).strong  # +4 GD
    assert not fest(1, 0, 2, 3, 4).strong


def test_rank_slots_reads_forms_by_match_id() -> None:
    ms = [match(i, 10 * i, 10 * i + 1, round_="round_of_16", **AD) for i in (1, 2)]
    plc = {(3, t): place(t, 4, c) for t, c in ((10, NE), (11, SE), (20, NE), (21, SE))}
    (slot,) = rank_slots(ms, plc, {2: (HOT, WARM)})
    assert [s.match.id for s in slot.ranked] == [2, 1]
    assert slot.ranked[0].home_form == HOT
