import json
from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest
from motd_fakes import DAY, FakeMt, board, form_row, leader_row, leaderboards, match, row

from motd_agent.run import is_picked, run, suggest_day
from motd_agent.scoring import SlotKey
from motd_agent.slack_post import EVENT_TYPE
from motw_agent.mt import MtError
from motw_agent.run import Out

U19 = (4, "U19")
AD = {"stage": "ad_cup", "label": "AD Cup", "competition": True, "round_": "group_stage"}


def conferences():
    return [
        {"id": 1, "name": "Northeast", "league": "Homegrown"},
        {"id": 2, "name": "Southeast", "league": "Homegrown"},
    ]


def tables():
    return {1: [row(t) for t in (10, 11, 12, 13, 14)], 2: [row(t) for t in (20, 21, 22, 23, 24)]}


def day_matches():
    return [
        # U17 Showcase: 5 matches; 10 vs 20 is 1st vs 1st across conferences.
        match(101, 14, 24),
        match(102, 10, 20),
        match(103, 11, 12),  # same conference
        match(104, 13, 99),  # 99 is in no table
        match(105, 21, 22),
        # U17 AD Cup: 4 matches, already picked.
        *(match(200 + i, 10 + i, 20 + i, **AD) for i in range(4)),
        # U19 Showcase: only 2 loaded.
        match(301, 10, 20, age=U19),
        match(302, 11, 21, age=U19),
    ]


def picked_ad_cup():
    return [{"age_group": "U17", "age_group_id": 3, "stage": "ad_cup", "match": {"id": 200}}]


def slack():
    client = MagicMock()
    client.chat_postMessage = AsyncMock(return_value={"ok": True, "ts": "999.1"})
    return client


class Notes:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[dict] = []
        self.fail = fail

    def __call__(self, **fields):
        self.sent.append(fields)
        if self.fail:
            raise RuntimeError("webhook down")


async def test_one_message_per_slot_skipping_picked_and_noting_too_few() -> None:
    mt = FakeMt(day_matches(), conferences(), tables(), picks=picked_ad_cup())
    out = Out(slack(), "C_PICKS")
    outcomes = await suggest_day(9, DAY, mt, out)

    assert {(k.age_group, k.stage): o for k, o in outcomes.items()} == {
        ("U17", "ad_cup"): "already_picked",
        ("U17", "showcase"): "posted",
        ("U19", "showcase"): "too_few_loaded",
    }
    suggestion, note = out.sent
    assert "U19 · Showcase — Wed Dec 2: only 2 matches loaded (need 4)" in note["text"]
    assert "blocks" not in note and "metadata" not in note

    blocks = suggestion["blocks"]
    assert blocks[0]["text"]["text"] == "U17 · Showcase — Wed Dec 2"
    assert blocks[1]["elements"][0]["text"] == "Top 3 from 5 Showcase matches at U17."
    actions = next(b for b in blocks if b.get("block_id") == "motd_actions")
    assert [(e["action_id"], e["value"]) for e in actions["elements"]] == [
        ("motd_pick_1", "1"),
        ("motd_pick_2", "2"),
        ("motd_pick_3", "3"),
        ("motd_skip", "skip"),
    ]
    meta = suggestion["metadata"]
    assert meta["event_type"] == EVENT_TYPE
    p = meta["event_payload"]
    assert (p["v"], p["tournament_id"], p["date"], p["status"]) == (1, 9, "2026-12-02", "open")
    assert p["slot"] == {
        "age_group": "U17",
        "age_group_id": 3,
        "stage": "showcase",
        "stage_label": "Showcase",
        "league": "Homegrown",
    }
    assert p["candidates"][0]["match_id"] == 102  # the cross-conference 1st vs 1st
    assert p["candidates"][0]["label"] == "Team 10 vs Team 20"
    assert all(r.keys() == {"text", "kind"} for c in p["candidates"] for r in c["reasons"])


async def test_power_rating_is_read_once_per_age_group_and_league() -> None:
    mt = FakeMt(day_matches(), conferences(), tables(), picks=picked_ad_cup())
    await suggest_day(9, DAY, mt, Out(slack(), "C"))
    assert [c for c in mt.calls if c[0] == "rankings"] == [
        ("rankings", "U17", "Homegrown"),
        ("rankings", "U19", "Homegrown"),
    ]


def test_unstaged_slot_matches_a_pick_with_no_stage() -> None:
    key = SlotKey(3, "U17", None, "(no stage)")
    assert is_picked(key, [{"age_group_id": 3, "stage": None}])
    assert is_picked(key, [{"age_group": "U17", "stage": ""}])
    assert not is_picked(key, [{"age_group_id": 3, "stage": "showcase"}])


async def test_dry_run_prints_json_and_never_notifies(capsys) -> None:
    mt = FakeMt(day_matches(), conferences(), tables(), picks=picked_ad_cup())
    notes = Notes()
    client = slack()
    code = await run(9, DAY, mt, Out(None, "C", dry_run=True), notify=notes, dry_run=True)
    assert code == 0 and not notes.sent and not client.chat_postMessage.await_count
    out = capsys.readouterr().out
    first = json.loads(out[: out.index("\n}\n") + 2])
    assert first["metadata"]["event_payload"]["slot"]["stage"] == "showcase"


async def test_a_failed_run_alerts_and_exits_1() -> None:
    notes = Notes()
    mt = FakeMt(MtError("GET /api/tournaments/9/matches: HTTP 502"))
    out = Out(slack(), "C")
    assert await run(9, DAY, mt, out, notify=notes) == 1
    [n] = notes.sent
    assert (n["source"], n["kind"], n["level"]) == ("motd-agent", "motd.run_failed", "error")
    assert "2026-12-02" in n["title"] and "502" in n["body"]
    assert not out.sent


async def test_a_failing_notify_never_raises() -> None:
    notes = Notes(fail=True)
    mt = FakeMt(RuntimeError("boom"))
    assert await run(9, DAY, mt, Out(slack(), "C"), notify=notes) == 1
    assert len(notes.sent) == 1


async def test_matches_but_nothing_posted_warns() -> None:
    notes = Notes()
    mt = FakeMt([match(301, 10, 20, age=U19)], conferences(), tables())
    assert await run(9, DAY, mt, Out(slack(), "C"), notify=notes) == 0
    [n] = notes.sent
    assert (n["kind"], n["level"]) == ("motd.no_candidates", "warn")
    assert "1 too_few_loaded" in n["body"]


async def test_a_posted_day_sends_no_alert() -> None:
    notes = Notes()
    mt = FakeMt(day_matches(), conferences(), tables(), picks=picked_ad_cup())
    assert await run(9, DAY, mt, Out(slack(), "C"), notify=notes) == 0
    assert not notes.sent


async def test_no_matches_is_a_quiet_no_op() -> None:
    notes = Notes()
    out = Out(slack(), "C")
    mt = FakeMt([])
    assert await run(9, DAY, mt, out, notify=notes) == 0
    assert not out.sent and not notes.sent
    assert [c[0] for c in mt.calls] == ["matches"]


async def test_outside_the_active_window_does_nothing() -> None:
    notes = Notes()
    mt = FakeMt(day_matches())
    after = dict(active_from=date(2026, 12, 1), active_to=date(2026, 12, 1))
    assert await run(9, DAY, mt, Out(slack(), "C"), notify=notes, **after) == 0
    assert not mt.calls and not notes.sent
    inside = dict(active_from=date(2026, 12, 1), active_to=date(2026, 12, 12))
    assert await run(9, DAY, FakeMt([]), Out(slack(), "C"), notify=notes, **inside) == 0


async def test_leaderboards_are_read_once_per_age_group_and_placed_league() -> None:
    confs = [*conferences(), {"id": 3, "name": "Northeast", "league": "Academy"}]
    mt = FakeMt(day_matches(), confs, tables(), picks=picked_ad_cup())
    await suggest_day(9, DAY, mt, Out(slack(), "C"))
    # Academy has a conference but no table rows: nobody placed, so no read.
    assert [c for c in mt.calls if c[0] == "leaderboards"] == [
        ("leaderboards", "U17", "Homegrown"),
        ("leaderboards", "U19", "Homegrown"),
    ]


def _showcase_reasons(out: Out) -> list[str]:
    p = out.sent[0]["metadata"]["event_payload"]
    return [r["text"] for c in p["candidates"] for r in c["reasons"]]


async def test_a_leaderboard_rank_becomes_a_reason() -> None:
    body = leaderboards(board("ga_pg", [leader_row(20, 2, 0.5)]))
    # Both titles go to 11 and 21, so match 102 (10 vs 20) has room for the leaderboard reason.
    t = tables()
    t[1][1] = row(11, gf=3.0, ga=0.5)
    t[2][1] = row(21, gf=3.0, ga=0.5)
    mt = FakeMt(day_matches(), conferences(), t, picks=picked_ad_cup(), leaders={"Homegrown": body})
    out = Out(slack(), "C")
    await suggest_day(9, DAY, mt, out)
    assert "Team 20: 2nd of 140 in U17 Homegrown for fewest conceded per match" in (
        _showcase_reasons(out)
    )


@pytest.mark.parametrize(
    "leaders", [{"Homegrown": None}, MtError("GET /api/leaderboards: HTTP 503"), RuntimeError("x")]
)
async def test_missing_or_failed_leaderboards_add_nothing_and_never_fail(leaders) -> None:
    notes = Notes()
    mt = FakeMt(day_matches(), conferences(), tables(), picks=picked_ad_cup(), leaders=leaders)
    out = Out(slack(), "C")
    assert await run(9, DAY, mt, out, notify=notes) == 0
    assert not notes.sent
    assert not any("per match" in t for t in _showcase_reasons(out))


async def test_the_suggestion_links_the_ranking_page(monkeypatch) -> None:
    monkeypatch.delenv("MT_WEB_URL", raising=False)
    mt = FakeMt(day_matches(), conferences(), tables(), picks=picked_ad_cup())
    out = Out(slack(), "C")
    await suggest_day(9, DAY, mt, out)
    texts = [
        e["text"] for b in out.sent[0]["blocks"] if b["type"] == "context" for e in b["elements"]
    ]
    assert (
        "Data: cross-conference leaders → "
        "<https://missingtable.com/ranking?age=U17&league=Homegrown|Ranking>"
    ) in texts


def test_the_ranking_league_is_the_top_candidates_when_both_share_it() -> None:
    from motd_fakes import place

    from motd_agent.scoring import rank_slots
    from motd_agent.slack_post import slot_league

    def league_of(home: str | None, away: str | None) -> str:
        pl = {
            (3, t): place(t, 1, c, league=lg)
            for t, c, lg in ((10, "Northeast", home), (20, "Southeast", away))
            if lg
        }
        [slot] = rank_slots([match(1, 10, 20)], pl)
        return slot_league(slot)

    assert league_of("Academy", "Academy") == "Academy"
    assert league_of("Academy", None) == "Academy"
    assert league_of("Academy", "Homegrown") == "Homegrown"
    assert league_of(None, None) == "Homegrown"


# --- SB-1998: auto-featured finals and Fest form ------------------------------------


def knockout_day():
    """U17 AD Cup: one final (MT features it) and four R16 matches."""
    ko = {"stage": "ad_cup", "label": "AD Cup", "competition": True}
    return [
        match(400, 10, 20, round_="final", **ko),
        *(match(401 + i, 11 + i, 21 + i, round_="round_of_16", **ko) for i in range(4)),
    ]


def auto_final():
    return [
        {
            "age_group": "U17",
            "age_group_id": 3,
            "stage": "ad_cup",
            "auto": True,
            "match": {"id": 400},
        }
    ]


async def test_an_auto_featured_final_neither_fills_the_slot_nor_is_offered() -> None:
    mt = FakeMt(knockout_day(), conferences(), tables(), picks=auto_final())
    out = Out(slack(), "C")
    outcomes = await suggest_day(9, DAY, mt, out)
    assert list(outcomes.values()) == ["posted"]
    ids = [c["match_id"] for c in out.sent[0]["metadata"]["event_payload"]["candidates"]]
    assert 400 not in ids and len(ids) == 3
    assert ("fest_forms", 400) not in mt.calls


async def test_a_final_is_never_offered_even_before_mt_lists_it() -> None:
    mt = FakeMt(knockout_day(), conferences(), tables())
    out = Out(slack(), "C")
    await suggest_day(9, DAY, mt, out)
    ids = [c["match_id"] for c in out.sent[0]["metadata"]["event_payload"]["candidates"]]
    assert 400 not in ids


def test_a_stored_pick_still_fills_the_slot_but_an_auto_one_does_not() -> None:
    key = SlotKey(3, "U17", "ad_cup", "AD Cup")
    assert not is_picked(key, auto_final())
    assert is_picked(key, [*auto_final(), {"age_group_id": 3, "stage": "ad_cup", "auto": False}])


async def test_two_in_form_teams_lead_and_name_their_fest_form() -> None:
    forms = {404: (form_row(3, 0, 0, 9, 1), form_row(2, 1, 0, 6, 2))}
    mt = FakeMt(knockout_day(), conferences(), tables(), picks=auto_final(), forms=forms)
    out = Out(slack(), "C")
    await suggest_day(9, DAY, mt, out)
    top = out.sent[0]["metadata"]["event_payload"]["candidates"][0]
    assert top["match_id"] == 404
    texts = [r["text"] for r in top["reasons"]]
    assert texts[:2] == ["Round of 16", "Both unbeaten at Fest (3-0-0 and 2-1-0)"]


async def test_unreadable_fest_form_never_fails_the_run() -> None:
    mt = FakeMt(knockout_day(), conferences(), tables(), forms=MtError("matchup down"))
    outcomes = await suggest_day(9, DAY, mt, Out(slack(), "C"))
    assert list(outcomes.values()) == ["posted"]


async def test_picked_slots_read_no_fest_form() -> None:
    mt = FakeMt(day_matches(), conferences(), tables(), picks=picked_ad_cup())
    await suggest_day(9, DAY, mt, Out(slack(), "C"))
    assert not [c for c in mt.calls if c[0] == "fest_forms" and 200 <= c[1] < 300]
