import pytest
from motd_fakes import match, place

from motd_agent.scoring import Leader, score
from motd_agent.writer import Pitch, check_draft, draft_for, pitch, write
from motw_agent.writer import Draft, Reason

NE, SE = "Northeast", "Southeast"


def clash(**kw) -> Pitch:
    return pitch(
        score(
            match(1, 10, 20, **kw),
            place(10, 1, NE, size=19, ppg=2.78, played=9, form=("W", "W", "D")),
            place(20, 3, SE, size=12, ppg=2.1, played=8),
        )
    )


def test_a_top3_clash_reads_like_the_brief_and_passes_its_checks() -> None:
    p = clash()
    d = draft_for(p)
    assert d.blurb == "Showcase MOTD: Northeast leader Team 10 meets Southeast #3 Team 20"
    texts = [r.text for r in d.reasons]
    assert texts[0] == "Cross-conference: Northeast meets Southeast"
    assert "Team 10: 1st of 19 in the Northeast, 2.78 PPG over 9 games" in texts
    assert 3 <= len(d.reasons) <= 5 and all(len(t) <= 200 for t in texts)
    assert check_draft(p, d) == []
    assert not write(p).fallback


def test_attack_vs_defense_cites_its_numbers() -> None:
    p = pitch(
        score(
            match(1, 10, 20),
            place(10, 6, NE, best_attack=True, gf_pm=2.33, played=9),
            place(20, 7, SE, best_defense=True, ga_pm=0.44, played=9),
        )
    )
    d = draft_for(p)
    assert d.blurb == (
        "Showcase MOTD: Northeast's top attack, Team 10, meets Southeast's lockdown defense, "
        "Team 20"
    )
    texts = [r.text for r in d.reasons]
    assert "Team 10: most goals in the Northeast, 2.33 per game over 9 games" in texts
    assert "Team 20: fewest conceded in the Southeast, 0.44 per game over 9 games" in texts
    assert not any("lockdown" in t or "top attack" in t for t in texts)
    assert check_draft(p, d) == []


def test_unplaced_teams_get_no_rank() -> None:
    p = pitch(score(match(1, 10, 20), place(10, 2, NE), None))
    d = draft_for(p)
    assert d.blurb == "Showcase MOTD: Northeast #2 Team 10 takes on Team 20"
    assert not any(f.id.endswith("pos:away") for f in p.facts)
    assert check_draft(p, d) == []
    # Inventing a rank for the unplaced team fails the number check.
    bad = Draft(blurb="Northeast #2 Team 10 takes on 5th-placed Team 20", reasons=d.reasons)
    assert any("numbers no fact states" in x for x in check_draft(p, bad))


def _with_reason(p: Pitch, text: str, fact_id: str) -> Draft:
    d = draft_for(p)
    kind = next(f.kind for f in p.facts if f.id == fact_id)
    return Draft(
        blurb=d.blurb, reasons=[*d.reasons[:3], Reason(text=text, kind=kind, fact_ids=[fact_id])]
    )


@pytest.mark.parametrize(
    "text",
    [
        "The Northeast is a stronger conference than the Southeast.",
        "Homegrown Northeast is better than Homegrown Southeast.",
        "A superior conference shows up today.",
        "Who plays in the toughest conference?",
    ],
)
def test_conferences_are_never_compared(text: str) -> None:
    p = clash()
    problems = check_draft(p, _with_reason(p, text, "1:xconf"))
    assert any("compares conferences" in x for x in problems)
    blurb_problems = check_draft(p, Draft(blurb=text, reasons=draft_for(p).reasons))
    assert any("blurb compares conferences" in x for x in blurb_problems)


@pytest.mark.parametrize(
    "text",
    [
        "The winner advances to the knockouts.",
        "A spot in the bracket is at stake.",
        "Seeding on the line.",
    ],
)
def test_a_showcase_match_never_talks_qualification(text: str) -> None:
    p = clash()  # showcase
    problems = check_draft(p, _with_reason(p, text, "1:stage"))
    assert any("showcase" in x for x in problems)
    assert any(
        "showcase" in x for x in check_draft(p, Draft(blurb=text, reasons=draft_for(p).reasons))
    )


def test_progression_talk_in_a_knockout_must_cite_the_stage() -> None:
    p = clash(stage="ad_cup", label="AD Cup", competition=True, round_="semifinal")
    ok = _with_reason(p, "Winner advances to the AD Cup final.", "1:stage")
    assert check_draft(p, ok) == []
    bad = _with_reason(p, "Winner advances to the AD Cup final.", "1:xconf")
    assert any("progression" in x for x in check_draft(p, bad))


# --- national rank gating ------------------------------------------------------------


def _nat(published: bool, home_cmp: bool, away_cmp: bool) -> Pitch:
    common = {"national_published": published, "tier": "A"}
    return pitch(
        score(
            match(1, 10, 20),
            place(10, 1, NE, national_rank=12, comparable_nationally=home_cmp, **common),
            place(20, 2, SE, national_rank=30, comparable_nationally=away_cmp, **common),
        )
    )


def test_national_rank_is_cited_only_when_published_and_both_comparable() -> None:
    p = _nat(True, True, True)
    nat = [f for f in p.facts if ":nat:" in f.id]
    assert [f.text for f in nat] == [
        "Team 10: #12 nationally in the MT Power Rating, tier A",
        "Team 20: #30 nationally in the MT Power Rating, tier A",
    ]
    assert check_draft(p, draft_for(p)) == []
    for gated in (_nat(False, True, True), _nat(True, True, False)):
        assert not any(":nat:" in f.id for f in gated.facts)
        bad = _with_reason(gated, "Team 10 is ranked nationally.", "1:pos:home")
        assert any("national" in x for x in check_draft(gated, bad))


def test_kickoff_is_shown_in_arizona_time():
    from motd_agent.slack_post import _kickoff

    # MT stores UTC: 01:00Z on Dec 3 is 6 PM on Dec 2 at the Fest.
    assert _kickoff("2026-12-03T01:00:00+00:00") == "6:00 PM MST"
    assert _kickoff("2026-12-02T09:00:00") == "9:00 AM MST"
    assert _kickoff("not a time") == "not a time"
    assert _kickoff(None) is None


def test_wording_is_short_and_stage_prefixed() -> None:
    import dataclasses

    from motd_agent.writer import blurb_prefix, in_conference, short_conference

    ppp_se = place(10, 1, "Southeast (Pro Player Pathway)")
    ppp_ne = place(20, 3, "Northeast (Pro Player Pathway)")
    assert short_conference(ppp_se, ppp_ne) == "Southeast"
    assert in_conference(ppp_se, ppp_ne) == "in the Southeast"
    m = match(1, 10, 20)
    assert blurb_prefix(m).endswith(" MOTD: ")
    assert blurb_prefix(dataclasses.replace(m, stage_key=None, stage_label=None)) == "MOTD: "


def test_the_only_for_compass_regions() -> None:
    from motd_agent.writer import in_conference

    assert in_conference(place(1, 1, "Northeast")) == "in the Northeast"
    assert in_conference(place(1, 1, "Mid-Atlantic")) == "in the Mid-Atlantic"
    assert in_conference(place(1, 1, "Mid-America")) == "in Mid-America"
    assert in_conference(place(1, 1, "Florida")) == "in Florida"


@pytest.mark.parametrize(
    ("board", "phrase"),
    [
        ("ppg", "points per match"),
        ("gf_pg", "goals per match"),
        ("ga_pg", "fewest conceded per match"),
        ("gd_pg", "goal difference per match"),
    ],
)
def test_a_leaderboard_rank_is_one_grounded_reason_per_team(board: str, phrase: str) -> None:
    lead = Leader(board, 2, 140, "U17", "Homegrown")
    p = pitch(
        score(
            match(1, 10, 20),
            place(10, 1, NE, leader=lead),
            place(20, 3, SE, leader=Leader("ppg", 9, 140, "U17", "Homegrown")),
        )
    )
    d = draft_for(p)
    texts = [r.text for r in d.reasons]
    assert f"Team 10: 2nd of 140 in U17 Homegrown for {phrase}" in texts
    assert "Team 20: 9th of 140 in U17 Homegrown for points per match" in texts
    assert [f.id for f in p.facts if ":lead:" in f.id] == ["1:lead:home", "1:lead:away"]
    # After each team's standing, before the stage.
    ids = [r.fact_ids[0].split(":", 1)[1] for r in d.reasons]
    assert ids[:5] == ["xconf", "pos:home", "pos:away", "lead:home", "lead:away"]
    assert check_draft(p, d) == []
    assert not write(p).fallback


def test_a_leaderboard_rank_needs_its_fact() -> None:
    p = clash()
    d = draft_for(p)
    bad = Reason(
        text="Team 10: 2nd of 140 in U17 Homegrown for points per match",
        kind="standings",
        fact_ids=["1:pos:home"],
    )
    assert check_draft(p, Draft(blurb=d.blurb, reasons=[*d.reasons[:3], bad]))


def test_central_reads_without_the() -> None:
    from motd_agent.writer import in_conference

    assert in_conference(place(1, 1, "Central (Pro Player Pathway)")) == "in Central"


# --- SB-1998: round and Fest form ------------------------------------------------------

from motd_agent.scoring import FestForm  # noqa: E402

KO = {"stage": "ad_cup", "label": "AD Cup", "competition": True}


def _fest(w: int, d: int, l: int, gf: int, ga: int) -> FestForm:  # noqa: E741
    f = FestForm.from_api(
        {
            "mp": w + d + l,
            "w": w,
            "d": d,
            "l": l,
            "gf": gf,
            "ga": ga,
            "gd": gf - ga,
            "ppg": (3 * w + d) / (w + d + l),
            "unbeaten": l == 0,
        }
    )
    assert f is not None
    return f


def _ko(round_: str, hf=None, af=None) -> Pitch:
    return pitch(
        score(match(1, 10, 20, round_=round_, **KO), place(10, 1, NE), place(20, 3, SE), hf, af)
    )


def test_semifinal_and_both_unbeaten_lead_the_reasons() -> None:
    p = _ko("semifinal", _fest(3, 0, 0, 9, 1), _fest(2, 1, 0, 6, 2))
    d = draft_for(p)
    assert [r.text for r in d.reasons][:2] == [
        "Semifinal",
        "Both unbeaten at Fest (3-0-0 and 2-1-0)",
    ]
    assert check_draft(p, d) == []


def test_both_in_form_but_not_unbeaten_states_records_and_gd() -> None:
    p = _ko("quarterfinal", _fest(2, 0, 1, 7, 2), _fest(3, 0, 0, 6, 1))
    texts = [r.text for r in draft_for(p).reasons]
    assert "Both in form at Fest (2-0-1, +5 GD and 3-0-0, +5 GD)" in texts
    assert check_draft(p, draft_for(p)) == []


def test_one_sided_form_is_one_line_per_team_and_null_gets_none() -> None:
    p = _ko("round_of_16", _fest(0, 1, 2, 1, 6), None)
    fest = [f.text for f in p.facts if ":fest" in f.id]
    assert fest == ["Team 10 at Fest: 0-1-2, 1 scored, 6 conceded"]
    assert check_draft(p, draft_for(p)) == []


def test_no_round_line_for_group_or_showcase() -> None:
    assert not [f for f in clash().facts if f.id.endswith(":round")]
    p = pitch(score(match(1, 10, 20, round_="group_stage", **KO), place(10, 1, NE), None))
    assert not [f for f in p.facts if f.id.endswith(":round")]


def test_progression_talk_may_cite_the_round() -> None:
    p = _ko("semifinal")
    ok = _with_reason(p, "Winner reaches the final.", "1:round")
    assert check_draft(p, ok) == []
