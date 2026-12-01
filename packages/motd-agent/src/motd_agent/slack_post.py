"""The MOTD suggestion message: Block Kit for people, metadata for sb-support's approval.

The metadata is the contract with sb-support (`sb_support/motd.py`), which reads it
back instead of keeping state. Change it in both places (and bump `v` when the change
isn't backward compatible):

    metadata.event_type = "motd_suggestion"
    metadata.event_payload = {
      "v": 1, "tournament_id": 9, "date": "YYYY-MM-DD", "status": "open" | "picked" | "skipped",
      "slot": {"age_group": "U17", "age_group_id": 3, "stage": "showcase" | null,
               "stage_label": "Showcase", "league": "Homegrown" | "Academy"},
      "candidates": [{"n": 1, "match_id": 4096, "label": "A vs B", "blurb": "...",
                      "reasons": [{"text": "...", "kind": "standings"}]}],
    }

Block ids: `motd_draft_<n>`, `motd_actions` (the buttons; they stay after a pick, since
picking another candidate just replaces the slot's pick), `motd_status`. Button action
ids: `motd_pick_<n>` (value "n"), `motd_skip`.

`slot.league` (SB-1934, optional: a reader defaults to Homegrown) names the ranking page
linked from the message, `{MT_WEB_URL}/ranking?age=<age group>&league=<league>`.
"""

from __future__ import annotations

import os
from datetime import date, datetime
from typing import Any
from urllib.parse import urlencode

from motd_agent.mt import TZ
from motd_agent.scoring import TIER_LABELS, Placement, Slot, SlotKey
from motd_agent.writer import Pitch, ordinal
from motw_agent.slack_post import draft_text
from motw_agent.writer import Draft, Written

EVENT_TYPE = "motd_suggestion"
CONTRACT_VERSION = 1
TOP_N = 3
MIN_CANDIDATES = 4  # fewer matches than this in a slot: not enough loaded to choose from
HELP = "Approvers: click a button. Picking again replaces this slot's pick in MissingTable."
DEFAULT_WEB_URL = "https://missingtable.com"
DEFAULT_LEAGUE = "Homegrown"


def ranking_link(age_group: str, league: str) -> str:
    """MT's cross-conference ranking page for an age group and league (MT SB-1933)."""
    base = (os.environ.get("MT_WEB_URL") or DEFAULT_WEB_URL).rstrip("/")
    return f"{base}/ranking?{urlencode({'age': age_group, 'league': league})}"


def slot_league(slot: Slot) -> str:
    """The league of the slot's top candidate when both its placed teams share one;
    Homegrown otherwise (mixed leagues, or nobody placed)."""
    top = slot.ranked[0] if slot.ranked else None
    leagues = (
        {p.league for p in (top.home, top.away) if p is not None and p.league} if top else set()
    )
    return leagues.pop() if len(leagues) == 1 else DEFAULT_LEAGUE


def day_label(day: date) -> str:
    return day.strftime("%a %b %-d")


def slot_title(key: SlotKey, day: date) -> str:
    return f"{key.age_group} · {key.stage_label} — {day_label(day)}"


def _team(p: Placement | None, name: str) -> str:
    if p is None or p.position is None:
        return f"{name} (not placed)"
    return f"{name} ({ordinal(p.position)}/{p.table_size} {p.conference_label})"


def _kickoff(value: str | None) -> str | None:
    if not value:
        return None
    try:
        kickoff = datetime.fromisoformat(value)
    except ValueError:
        return value
    if kickoff.tzinfo is not None:  # MT sends UTC; the Fest is played in Arizona
        kickoff = kickoff.astimezone(TZ)
    return kickoff.strftime("%-I:%M %p MST")


def candidate_blocks(n: int, p: Pitch, w: Written) -> list[dict[str, Any]]:
    s, m = p.scored, p.match
    bits = [TIER_LABELS[s.tier], f"score {s.score:.1f}"]
    if (k := _kickoff(m.scheduled_kickoff)) is not None:
        bits.insert(0, k)
    if m.stage_group:
        bits.insert(0, m.stage_group)
    head = f"*#{n}  {_team(s.home, m.home.name)} vs {_team(s.away, m.away.name)}*\n" + " · ".join(
        bits
    )
    low = [x for x in (s.home, s.away) if x is not None and x.low_sample]
    if low:
        who = ", ".join(f"{x.team} ({x.played} games)" for x in low)
        head += f"\n:warning: _Low sample: {who}._"
    reasons = [r.model_dump(include={"text", "kind"}) for r in w.draft.reasons]
    return [
        {"type": "section", "block_id": f"motd_cand_{n}", "text": {"type": "mrkdwn", "text": head}},
        {
            "type": "section",
            "block_id": f"motd_draft_{n}",
            "text": {"type": "mrkdwn", "text": draft_text(n, w.draft.blurb, reasons, w.fallback)},
        },
        {"type": "divider"},
    ]


def actions_block(count: int) -> dict[str, Any]:
    buttons: list[dict[str, Any]] = [
        {
            "type": "button",
            "action_id": f"motd_pick_{n}",
            "text": {"type": "plain_text", "text": f"Pick #{n}"},
            "value": str(n),
        }
        | ({"style": "primary"} if n == 1 else {})
        for n in range(1, count + 1)
    ]
    buttons.append(
        {
            "type": "button",
            "action_id": "motd_skip",
            "text": {"type": "plain_text", "text": "Skip"},
            "value": "skip",
        }
    )
    return {"type": "actions", "block_id": "motd_actions", "elements": buttons}


def metadata(
    tournament_id: int,
    day: date,
    key: SlotKey,
    picks: list[tuple[Pitch, Draft]],
    league: str = DEFAULT_LEAGUE,
) -> dict[str, Any]:
    return {
        "event_type": EVENT_TYPE,
        "event_payload": {
            "v": CONTRACT_VERSION,
            "tournament_id": tournament_id,
            "date": day.isoformat(),
            "status": "open",
            "slot": key.as_dict() | {"league": league},
            "candidates": [
                {
                    "n": n,
                    "match_id": p.match.id,
                    "label": p.match.label,
                    "blurb": d.blurb,
                    "reasons": [r.model_dump(include={"text", "kind"}) for r in d.reasons],
                }
                for n, (p, d) in enumerate(picks, 1)
            ],
        },
    }


def suggestion_message(
    tournament_id: int, day: date, slot: Slot, written: list[tuple[Pitch, Written]]
) -> dict[str, Any]:
    """kwargs for chat.postMessage (without `channel`)."""
    key = slot.key
    league = slot_league(slot)
    link = ranking_link(key.age_group, league)
    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": slot_title(key, day)}},
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        f"Top {len(written)} from {slot.size} {key.stage_label} matches "
                        f"at {key.age_group}."
                    ),
                }
            ],
        },
    ]
    for n, (p, w) in enumerate(written, 1):
        blocks += candidate_blocks(n, p, w)
    blocks.append(actions_block(len(written)))
    blocks.append(
        {
            "type": "context",
            "elements": [
                {"type": "mrkdwn", "text": f"Data: cross-conference leaders → <{link}|Ranking>"}
            ],
        }
    )
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": HELP}]})
    text = f"MOTD {slot_title(key, day)}: " + "; ".join(
        f"#{n} {p.match.label}" for n, (p, _) in enumerate(written, 1)
    )
    return {
        "text": text,
        "blocks": blocks,
        "metadata": metadata(tournament_id, day, key, [(p, w.draft) for p, w in written], league),
    }


def too_few_message(day: date, slot: Slot) -> dict[str, Any]:
    return {
        "text": (
            f"MOTD {slot_title(slot.key, day)}: only {slot.size} "
            f"{'match' if slot.size == 1 else 'matches'} loaded (need {MIN_CANDIDATES}), "
            "so no suggestion. Pick by hand if needed: `mt tournament motd candidates`."
        )
    }
