"""MOTD approval through Slack, with a fake Slack workspace and MT behind httpx.MockTransport."""

from __future__ import annotations

import copy
import json
from typing import Any

import httpx
import pytest

from sb_support.motd import MotdApi, MotdCandidate, MotdReason, MotdSuggestion
from sb_support.slack_motd import NOT_ALLOWED, NOT_CONFIGURED, MotdConfig, MotdSlack
from sb_support.slack_motw import SAVE_FAILED

CHANNEL, APPROVER, OTHER, SUGG_TS = "C_PICKS", "U_OWNER", "U_RANDO", "100.1"
SLOT = {"age_group": "U17", "age_group_id": 3, "stage": "ad_cup", "stage_label": "AD Cup"}


def suggestion(slot: dict[str, Any] | None = None) -> MotdSuggestion:
    def cand(n: int, match_id: int, label: str) -> MotdCandidate:
        reasons = (MotdReason(f"r{n}a", "storyline"), MotdReason(f"r{n}b", "standings"))
        return MotdCandidate(n, match_id, label, f"Blurb {n}", reasons)

    return MotdSuggestion(
        9,
        "2026-12-02",
        dict(slot or SLOT),
        (
            cand(1, 4096, "Almaden FC vs Forward Madison FC"),
            cand(2, 5120, "Seacoast vs Bayside"),
            cand(3, 6200, "FCW vs Met Oval"),
        ),
    )


def message(s: MotdSuggestion) -> dict[str, Any]:
    blocks: list[dict[str, Any]] = [{"type": "header", "text": {"type": "plain_text", "text": "x"}}]
    for c in s.candidates:
        blocks.append(
            {
                "type": "section",
                "block_id": f"motd_draft_{c.n}",
                "text": {"type": "mrkdwn", "text": "d"},
            }
        )
    blocks.append({"type": "actions", "block_id": "motd_actions", "elements": []})
    return {"ts": SUGG_TS, "text": "MOTD", "blocks": blocks, "metadata": s.to_metadata()}


class FakeSlack:
    def __init__(self, s: MotdSuggestion | None = None) -> None:
        self.messages = {SUGG_TS: message(s or suggestion())}
        self.posted: list[dict[str, Any]] = []
        self.ephemeral: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []

    async def conversations_history(self, **kw: Any) -> dict[str, Any]:
        assert kw["include_all_metadata"] is True and kw["inclusive"] is True
        msg = self.messages.get(kw["latest"])
        return {"ok": True, "messages": [copy.deepcopy(msg)] if msg else []}

    async def chat_update(self, **kw: Any) -> dict[str, Any]:
        self.updates.append(kw)
        msg = self.messages[kw["ts"]]
        msg["blocks"], msg["metadata"] = kw["blocks"], kw["metadata"]
        return {"ok": True}

    async def chat_postMessage(self, **kw: Any) -> dict[str, Any]:
        self.posted.append(kw)
        return {"ok": True, "ts": f"200.{len(self.posted)}"}

    async def chat_postEphemeral(self, **kw: Any) -> dict[str, Any]:
        self.ephemeral.append(kw)
        return {"ok": True}

    def suggestion(self) -> MotdSuggestion:
        s = MotdSuggestion.from_metadata(self.messages[SUGG_TS]["metadata"])
        assert s is not None
        return s

    def block(self, block_id: str) -> dict[str, Any] | None:
        blocks = self.messages[SUGG_TS]["blocks"]
        return next((b for b in blocks if b.get("block_id") == block_id), None)


class Mt:
    """MT's POST /api/admin/tournaments/{tid}/motd, scripted."""

    def __init__(self, *responses: httpx.Response) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        return self.responses.pop(0) if self.responses else httpx.Response(200, json={})

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


class Notes:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[dict[str, Any]] = []
        self.fail = fail

    def __call__(self, **fields: Any) -> None:
        self.sent.append(fields)
        if self.fail:
            raise RuntimeError("webhook down")


def motd(mt: Mt, notes: Notes | None = None, token: str = "motd-tok") -> MotdSlack:
    http = httpx.AsyncClient(transport=httpx.MockTransport(mt))
    api = MotdApi("https://mt.test", token=token, http=http, web_url="https://web.test")
    return MotdSlack(MotdConfig(frozenset({APPROVER})), api, notify=notes or Notes())


def click(action_id: str, user: str = APPROVER) -> dict[str, Any]:
    return {
        "type": "block_actions",
        "user": {"id": user},
        "channel": {"id": CHANNEL},
        "container": {"message_ts": SUGG_TS, "channel_id": CHANNEL},
        "actions": [{"action_id": action_id, "value": action_id.rsplit("_", 1)[-1]}],
    }


async def test_approve_posts_the_pick_with_guards_and_token() -> None:
    mt, notes, slack = Mt(), Notes(), FakeSlack()
    await motd(mt, notes).on_action(click("motd_pick_1"), slack)

    [req] = mt.requests
    assert req.method == "POST" and req.url.path == "/api/admin/tournaments/9/motd"
    assert req.headers["Authorization"] == "Bearer motd-tok"
    assert req.headers["X-MT-Client"] == "sb-agents"
    assert mt.bodies() == [
        {
            "match_id": 4096,
            "match_date": "2026-12-02",
            "age_group_id": 3,
            "stage": "ad_cup",
            "blurb": "Blurb 1",
            "reasons": [{"text": "r1a"}, {"text": "r1b"}],
        }
    ]
    s = slack.suggestion()
    assert (s.status, s.extra["picked"], s.extra["by"]) == ("picked", 1, APPROVER)
    assert slack.block("motd_actions") is not None  # still pickable: a re-pick replaces
    status = slack.block("motd_status")
    assert status["elements"][0]["text"] == (
        f"✅ Picked #1 (Almaden FC vs Forward Madison FC) by <@{APPROVER}>"
    )
    [thread] = slack.posted
    assert thread == {
        "channel": CHANNEL,
        "thread_ts": SUGG_TS,
        "text": f"✅ Picked #1 by <@{APPROVER}>",
    }

    [n] = notes.sent
    assert (n["source"], n["kind"], n["level"]) == ("motd-agent", "motd.picked", "info")
    assert n["title"] == "U17 · AD Cup: Almaden FC vs Forward Madison FC"
    assert n["body"] == "Blurb 1"
    assert n["links"] == [
        ("MT match 4096", "https://mt.test/api/matches/4096"),
        ("U17 Homegrown ranking", "https://web.test/ranking?age=U17&league=Homegrown"),
    ]


async def test_the_announcement_links_the_slots_league_ranking() -> None:
    mt, notes = Mt(), Notes()
    slack = FakeSlack(suggestion({**SLOT, "league": "Academy"}))
    await motd(mt, notes).on_action(click("motd_pick_1"), slack)
    [n] = notes.sent
    assert n["links"][1] == (
        "U17 Academy ranking",
        "https://web.test/ranking?age=U17&league=Academy",
    )


def test_the_web_url_comes_from_mt_web_url(monkeypatch) -> None:
    monkeypatch.setenv("MT_WEB_URL", "https://staging.mt.test/")
    assert MotdApi("https://api.test", token="t").ranking_link("U19", "Homegrown") == (
        "https://staging.mt.test/ranking?age=U19&league=Homegrown"
    )
    monkeypatch.delenv("MT_WEB_URL")
    assert MotdApi("https://api.test", token="t").web_url == "https://missingtable.com"


async def test_an_unstaged_slot_sends_no_stage_guard() -> None:
    slot = {"age_group": "U17", "age_group_id": 3, "stage": None, "stage_label": "(no stage)"}
    mt = Mt()
    await motd(mt).on_action(click("motd_pick_2"), FakeSlack(suggestion(slot)))
    [body] = mt.bodies()
    assert "stage" not in body and body["age_group_id"] == 3 and body["match_id"] == 5120


async def test_a_failing_notify_never_fails_the_approval() -> None:
    mt, notes, slack = Mt(), Notes(fail=True), FakeSlack()
    await motd(mt, notes).on_action(click("motd_pick_2"), slack)
    assert len(mt.requests) == 1 and len(notes.sent) == 1
    assert slack.suggestion().status == "picked"
    assert slack.posted[-1]["text"] == f"✅ Picked #2 by <@{APPROVER}>"
    assert not slack.ephemeral


async def test_mt_400_is_a_stale_suggestion_in_the_thread_with_no_retry() -> None:
    detail = "Match 4096 is on 2026-12-03, not 2026-12-02"
    mt, notes, slack = Mt(httpx.Response(400, json={"detail": detail})), Notes(), FakeSlack()
    await motd(mt, notes).on_action(click("motd_pick_1"), slack)

    assert len(mt.requests) == 1  # no retry
    [thread] = slack.posted
    assert thread["thread_ts"] == SUGG_TS and "stale" in thread["text"] and detail in thread["text"]
    assert not slack.updates and slack.suggestion().status == "open"  # left open
    assert not notes.sent and not slack.ephemeral


async def test_re_approving_another_candidate_replaces_the_pick() -> None:
    mt, notes, slack = Mt(), Notes(), FakeSlack()
    m = motd(mt, notes)
    await m.on_action(click("motd_pick_1"), slack)
    await m.on_action(click("motd_pick_3"), slack)

    assert [b["match_id"] for b in mt.bodies()] == [4096, 6200]
    s = slack.suggestion()
    assert (s.status, s.extra["picked"]) == ("picked", 3)
    statuses = [b for b in slack.messages[SUGG_TS]["blocks"] if b.get("block_id") == "motd_status"]
    assert len(statuses) == 1 and "#3" in statuses[0]["elements"][0]["text"]
    assert [n["title"].split(": ")[1] for n in notes.sent] == [
        "Almaden FC vs Forward Madison FC",
        "FCW vs Met Oval",
    ]


async def test_a_non_approver_writes_nothing() -> None:
    mt, slack = Mt(), FakeSlack()
    await motd(mt).on_action(click("motd_pick_1", user=OTHER), slack)
    assert not mt.requests and not slack.updates
    assert slack.ephemeral == [{"channel": CHANNEL, "user": OTHER, "text": NOT_ALLOWED}]


async def test_without_a_token_the_approver_is_told_writes_are_not_configured() -> None:
    mt, slack = Mt(), FakeSlack()
    await motd(mt, token="").on_action(click("motd_pick_1"), slack)
    assert not mt.requests
    assert slack.ephemeral[0]["text"] == NOT_CONFIGURED


async def test_other_mt_errors_are_generic_and_leave_the_buttons() -> None:
    mt, slack = Mt(httpx.Response(403, text="token expired")), FakeSlack()
    await motd(mt).on_action(click("motd_pick_1"), slack)
    [eph] = slack.ephemeral
    assert eph["text"] == SAVE_FAILED and "403" not in eph["text"]
    assert slack.suggestion().status == "open" and not slack.posted


async def test_skip_marks_the_slot_skipped_and_removes_the_buttons() -> None:
    mt, slack = Mt(), FakeSlack()
    await motd(mt).on_action(click("motd_skip"), slack)
    assert not mt.requests
    assert slack.suggestion().status == "skipped"
    assert slack.block("motd_actions") is None
    assert slack.block("motd_status")["elements"][0]["text"] == f"⏭️ Skipped by <@{APPROVER}>"


@pytest.mark.parametrize(
    ("env", "want"),
    [
        ({"MOTD_APPROVERS": "U1, U2", "MOTW_APPROVERS": "U9"}, {"U1", "U2"}),
        ({"MOTW_APPROVERS": "U9"}, {"U9"}),
        ({"MOTD_APPROVERS": "", "MOTW_APPROVERS": "U9"}, set()),  # set but empty: nobody
    ],
)
def test_approvers_fall_back_to_motw(monkeypatch, env: dict[str, str], want: set[str]) -> None:
    monkeypatch.delenv("MOTD_APPROVERS", raising=False)
    monkeypatch.delenv("MOTW_APPROVERS", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert MotdConfig.from_env().approvers == frozenset(want)


def test_metadata_round_trips_and_rejects_other_versions() -> None:
    s = suggestion()
    assert MotdSuggestion.from_metadata(s.to_metadata()) == s
    meta = s.to_metadata()
    meta["event_payload"]["v"] = 2
    assert MotdSuggestion.from_metadata(meta) is None
    assert MotdSuggestion.from_metadata({"event_type": "motw_suggestion"}) is None


def test_the_bolt_app_registers_the_motd_buttons(monkeypatch) -> None:
    from unittest.mock import MagicMock

    from slack_bolt.async_app import AsyncApp

    from sb_support import slack as slack_mod

    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    actions: list[Any] = []
    monkeypatch.setattr(AsyncApp, "event", lambda self, name: lambda fn: fn)
    monkeypatch.setattr(AsyncApp, "action", lambda self, a: actions.append(a) or (lambda fn: fn))
    slack_mod.build_app(MagicMock(), MagicMock(), motd(Mt()))
    patterns = [getattr(a, "pattern", a) for a in actions]
    assert r"^motd_pick_(\d+)$" in patterns and "motd_skip" in patterns
