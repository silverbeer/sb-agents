"""The MOTD suggestion contract between motd-agent (writes it) and sb-support (reads it).

Two packages, no shared contract code: this test keeps them agreeing (SB-1928).
"""

from datetime import date

from motd_agent.mt import Match, Team
from motd_agent.scoring import Placement, rank_slots
from motd_agent.slack_post import CONTRACT_VERSION, ranking_link, suggestion_message
from motd_agent.writer import pitch, write
from sb_support.motd import CONTRACT_VERSION as SB_CONTRACT_VERSION
from sb_support.motd import MotdApi, MotdSuggestion, pick_body
from sb_support.slack_motd import PICK_ACTION, SKIP_ACTION

DAY = date(2026, 12, 2)


def posted() -> dict:
    matches = [
        Match(
            id=4000 + i,
            match_date=DAY,
            age_group_id=3,
            age_group="U17",
            home=Team(10 + i, f"Home {i}"),
            away=Team(20 + i, f"Away {i}"),
            stage_key="ad_cup",
            stage_label="AD Cup",
            stage_competition=True,
            tournament_round="group_stage",
        )
        for i in range(5)
    ]
    placements = {
        (3, 10 + i): Placement(10 + i, f"Home {i}", "Northeast", "Homegrown", i + 1, 10, 8, 2.0)
        for i in range(5)
    } | {
        (3, 20 + i): Placement(20 + i, f"Away {i}", "Southeast", "Homegrown", i + 1, 10, 8, 1.5)
        for i in range(5)
    }
    [slot] = rank_slots(matches, placements)
    written = [(p, write(p)) for p in (pitch(s) for s in slot.ranked[:3])]
    return suggestion_message(9, DAY, slot, written)


def test_sb_support_reads_what_motd_agent_posts() -> None:
    msg = posted()
    s = MotdSuggestion.from_metadata(msg["metadata"])
    assert s is not None
    assert (s.tournament_id, s.date, s.status) == (9, "2026-12-02", "open")
    assert s.slot_label == "U17 · AD Cup"
    assert [(c.n, c.match_id) for c in s.candidates] == [(1, 4000), (2, 4001), (3, 4002)]
    assert all(c.blurb and c.reasons for c in s.candidates)
    body = pick_body(s, s.candidates[0])
    assert (body["match_date"], body["age_group_id"], body["stage"]) == ("2026-12-02", 3, "ad_cup")


def test_block_ids_and_action_ids_match() -> None:
    msg = posted()
    actions = next(b for b in msg["blocks"] if b.get("block_id") == "motd_actions")
    action_ids = [e["action_id"] for e in actions["elements"]]
    assert all(PICK_ACTION.match(a) for a in action_ids[:-1]) and action_ids[-1] == SKIP_ACTION
    assert [e["value"] for e in actions["elements"][:-1]] == ["1", "2", "3"]


def test_the_slot_league_is_read_back_and_both_sides_link_the_same_ranking(monkeypatch) -> None:
    monkeypatch.setenv("MT_WEB_URL", "https://web.test")
    msg = posted()
    # The league is an additive field: same contract version on both sides.
    assert msg["metadata"]["event_payload"]["v"] == CONTRACT_VERSION == SB_CONTRACT_VERSION == 1
    assert msg["metadata"]["event_payload"]["slot"]["league"] == "Homegrown"
    s = MotdSuggestion.from_metadata(msg["metadata"])
    assert s is not None and s.league == "Homegrown"
    link = ranking_link("U17", "Homegrown")
    assert MotdApi("https://api.test", token="t").ranking_link("U17", s.league) == link
    assert any(link in e.get("text", "") for b in msg["blocks"] for e in b.get("elements", []))


def test_a_suggestion_without_a_league_still_reads_as_homegrown() -> None:
    meta = posted()["metadata"]
    del meta["event_payload"]["slot"]["league"]
    s = MotdSuggestion.from_metadata(meta)
    assert s is not None and s.league == "Homegrown"
