"""The two scheduled runs: Tuesday's suggestion and Thursday's reminder (SB-1545).

One Match of the Week per slot (pool + age group, SB-1640), so each run goes slot by
slot, one Slack message per slot:

    suggest: slot picked? note + stop. Else candidates → top 3 → drafts → post.
    remind:  slot picked? nothing. Tuesday's post missing? post fresh suggestions.
             skipped? nothing. Else reply in its thread, @mentioning the approvers.

Never writes to MT. The pick itself is made by an approver in Slack and written by
sb-support (SB-1546).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

from pydantic_ai import Agent

from motw_agent.candidates import MotwCandidate
from motw_agent.mt import SLOTS, MtError, MtReader, Slot, expiry_warning
from motw_agent.slack_post import (
    TOP_N,
    find_suggestion,
    note_message,
    suggestion_message,
    week_label,
)
from motw_agent.writer import Draft, Written, write
from sb_evals import guarded
from sb_obs import model_name, track_run

log = logging.getLogger("motw_agent")

SuggestOutcome = Literal["posted", "already_picked", "none", "error"]
RemindOutcome = Literal["picked", "skipped", "reminded", SuggestOutcome]
# Scores the drafts just posted, given them and the writer's model name; returns the thread line.
PostedEval = Callable[[list[tuple[MotwCandidate, Written]], str], Awaitable[str]]
# Well inside the Job's 600s deadline: a slow judge must not get the Job killed.
EVAL_TIMEOUT_S = 180
EVAL_REPLY_TIMEOUT_S = 30
EVAL_DID_NOT_COMPLETE = "Eval: didn't complete. It's logged."
DEFAULT_ALERT_CHANNEL = "C0CDUDR6N6N"  # #sb-alerts: a person must act


@dataclass
class Config:
    channel: str  # #mt-admin-picks channel id (MOTW_SLACK_CHANNEL)
    approvers: list[str] = field(default_factory=list)  # Slack user ids (MOTW_APPROVERS)
    alert_channel: str = DEFAULT_ALERT_CHANNEL  # #sb-alerts (MOTW_ALERT_CHANNEL), SB-2321

    @classmethod
    def from_env(cls) -> Config:
        approvers = os.environ.get("MOTW_APPROVERS", "")
        return cls(
            channel=os.environ.get("MOTW_SLACK_CHANNEL", "").strip(),
            approvers=[a.strip() for a in approvers.split(",") if a.strip()],
            alert_channel=os.environ.get("MOTW_ALERT_CHANNEL", DEFAULT_ALERT_CHANNEL).strip(),
        )


NoteKind = Literal["picked", "none", "error"]
MT_DID_NOT_ANSWER = "MT didn't answer"


@dataclass(frozen=True)
class Note:
    """A slot's plain outcome: no buttons, nothing to pick (SB-2321)."""

    slot: Slot | None
    kind: NoteKind
    detail: str = ""  # the pick, MT's reason for no fixtures, or a Slack-safe error cause

    def phrase(self) -> str:
        detail = f" ({self.detail})" if self.detail else ""
        if self.kind == "picked":
            return f"already picked{detail}. Leaving it alone"
        if self.kind == "none":
            return f"no eligible fixtures{detail}"
        return f"couldn't read MT ({self.detail or MT_DID_NOT_ANSWER}). It's logged"


def _label(week: date, slot: Slot | None) -> str:
    return (
        f"{slot.label}, week of {week_label(week)}" if slot else f"the week of {week_label(week)}"
    )


def single_note_text(week: date, note: Note) -> str:
    label = _label(week, note.slot)
    if note.kind == "picked":
        return f"MOTW: {label} is {note.phrase()}."
    if note.kind == "none":
        return f"MOTW: {note.phrase().replace('fixtures', f'fixtures for {label}', 1)}."
    return f"MOTW: {label}: {note.phrase()}."


def notes_text(week: date, notes: list[Note], every_slot: bool) -> str:
    """One message for a run's notes. The same outcome everywhere is one line."""
    head = f"MOTW, week of {week_label(week)}"
    if len(notes) == 1:
        return single_note_text(week, notes[0])
    kinds = {(n.kind, n.detail) for n in notes}
    if len(kinds) == 1 and notes[0].kind != "picked":
        n = notes[0]
        labels = ", ".join(x.slot.label for x in notes if x.slot)
        if n.kind == "none":
            where = "any league or age group" if every_slot else labels
            detail = f" ({n.detail})" if n.detail else ""
            return f"{head}: no eligible fixtures in {where}{detail}."
        where = "every league and age group" if every_slot else labels
        return (
            f"{head}: couldn't read MT for {where} ({n.detail or MT_DID_NOT_ANSWER}). It's logged."
        )
    lines = [f"• {n.slot.label if n.slot else 'all'}: {n.phrase()}." for n in notes]
    return f"{head}:\n" + "\n".join(lines)


class Out:
    """Where messages go: Slack, or stdout for --dry-run. Reads always use Slack if given.

    While `notes` is a list (a run over several slots), plain outcomes are collected there
    and posted once by `flush_notes`, not one message per slot (SB-2321).
    """

    def __init__(self, client: Any | None, channel: str, dry_run: bool = False) -> None:
        self.client, self.channel, self.dry_run = client, channel, dry_run
        self.sent: list[dict[str, Any]] = []
        self.notes: list[Note] | None = None

    async def note(self, week: date, note: Note) -> None:
        if self.notes is not None:
            self.notes.append(note)
        else:
            await self.post(**note_message(single_note_text(week, note)))

    async def flush_notes(self, week: date, every_slot: bool) -> None:
        notes, self.notes = self.notes or [], None
        if notes:
            await self.post(**note_message(notes_text(week, notes, every_slot)))

    async def post(self, **kwargs: Any) -> str | None:
        """Send one message; returns its Slack ts, or None when nothing was really posted."""
        self.sent.append(kwargs)
        if self.dry_run or self.client is None:
            json.dump(kwargs, sys.stdout, indent=1, default=str)
            sys.stdout.write("\n")
            return None
        response = await self.client.chat_postMessage(channel=self.channel, **kwargs)
        return response["ts"]

    async def find_suggestion(self, week: date, slot: Slot | None = None) -> dict[str, Any] | None:
        if self.client is None:
            return None
        return await find_suggestion(self.client, self.channel, week, slot)


def _pick_label(pick: dict[str, Any]) -> str:
    m = pick.get("match") or {}
    home, away = m.get("home_team_name"), m.get("away_team_name")
    return f"{home} vs {away}" if home and away else f"match {m.get('id', '?')}"


async def _report_eval(
    evaluate: PostedEval,
    posted: list[tuple[MotwCandidate, Written]],
    model: str,
    out: Out,
    thread_ts: str,
) -> None:
    """Score the post and reply in its thread. The post is out: nothing here may fail the run."""
    line = await guarded(
        lambda: evaluate(posted, model),
        timeout_s=EVAL_TIMEOUT_S,
        fallback=EVAL_DID_NOT_COMPLETE,
        label="evaluating the posted drafts",
    )
    await guarded(
        lambda: out.post(thread_ts=thread_ts, text=line),
        timeout_s=EVAL_REPLY_TIMEOUT_S,
        fallback=None,
        label="posting the eval result",
    )


async def suggest(
    week: date,
    mt: MtReader,
    writer: Agent[MotwCandidate, Draft],
    out: Out,
    *,
    caller: str = "cron",
    evaluate: PostedEval | None = None,
    slot: Slot | None = None,
) -> SuggestOutcome:
    try:
        pick = await mt.current_pick(week, slot)
    except MtError as exc:
        log.exception("reading the week's pick failed")
        await out.note(week, Note(slot, "error", exc.reason or ""))
        return "error"
    if pick:
        await out.note(week, Note(slot, "picked", _pick_label(pick)))
        return "already_picked"

    reason = ""
    try:
        result = await mt.candidates(week, slot=slot)
    except MtError as exc:
        log.exception("suggest_motw_candidates failed")
        result, reason = None, exc.reason or ""
    if result is None or result.error is not None or result.candidates is None:
        if result is not None and result.error is not None:
            log.error("suggest_motw_candidates error: %s", result.error.model_dump())
        await out.note(week, Note(slot, "error", reason))
        return "error"
    if result.current_pick is not None:  # picked between the two reads
        await out.note(week, Note(slot, "picked"))
        return "already_picked"
    if not result.candidates:
        await out.note(week, Note(slot, "none", (result.reason or "").strip().rstrip(".")))
        return "none"

    top = result.candidates[:TOP_N]
    with track_run("motw-agent", caller=caller, model=writer.model) as run:
        written = await asyncio.gather(*(write(writer, c) for c in top))
        for w in written:
            if w.usage is not None:
                run.record_usage(w.usage)
            if w.fallback:
                log.warning("draft fell back to plain facts: %s", w.problems)
        run.confidence = "low" if any(w.fallback for w in written) else "high"
    posted = list(zip(top, written, strict=True))
    ts = await out.post(**suggestion_message(week, result, posted, slot))
    if evaluate is not None and ts is not None:
        await _report_eval(evaluate, posted, model_name(writer.model), out, ts)
    return "posted"


async def remind(
    week: date,
    mt: MtReader,
    writer: Agent[MotwCandidate, Draft],
    out: Out,
    approvers: list[str],
    *,
    evaluate: PostedEval | None = None,
    slot: Slot | None = None,
) -> RemindOutcome:
    try:
        pick = await mt.current_pick(week, slot)
    except MtError:
        log.exception("reading the week's pick failed; not reminding")
        return "error"
    if pick:
        return "picked"
    post = await out.find_suggestion(week, slot)
    if post is None:
        log.warning("no suggestion found for %s %s; posting fresh suggestions", week, slot)
        return await suggest(
            week, mt, writer, out, caller="cron-remind", evaluate=evaluate, slot=slot
        )
    payload = (post.get("metadata") or {}).get("event_payload") or {}
    if payload.get("status") == "skipped":
        return "skipped"
    who = " ".join(f"<@{a}>" for a in approvers)
    what = f"{slot.label} Match of the Week" if slot else "Match of the Week"
    await out.post(
        thread_ts=post["ts"],
        text=(
            f"{who} Reminder: no {what} picked for the week of {week_label(week)} yet. "
            "Use the buttons above, or reply `pick N` here."
        ).strip(),
    )
    return "reminded"


def overall(outcomes: list[str]) -> str:
    """One outcome for a run over several slots: any error is an error (the Job fails)."""
    for o in ("error", "posted", "reminded"):
        if o in outcomes:
            return o
    return outcomes[0] if outcomes else "none"


async def suggest_week(
    week: date,
    mt: MtReader,
    writer: Agent[MotwCandidate, Draft],
    out: Out,
    *,
    slots: tuple[Slot, ...] = SLOTS,
    evaluate: PostedEval | None = None,
) -> dict[Slot, SuggestOutcome]:
    """Tuesday: one suggestion per slot, in order. A failed slot does not stop the rest.
    Slots with nothing to pick share one note."""
    out.notes = []
    outcomes = {
        slot: await suggest(week, mt, writer, out, evaluate=evaluate, slot=slot) for slot in slots
    }
    await out.flush_notes(week, set(slots) == set(SLOTS))
    return outcomes


async def remind_week(
    week: date,
    mt: MtReader,
    writer: Agent[MotwCandidate, Draft],
    out: Out,
    approvers: list[str],
    *,
    slots: tuple[Slot, ...] = SLOTS,
    evaluate: PostedEval | None = None,
) -> dict[Slot, RemindOutcome]:
    """Thursday: nudge each slot that is still unpicked and not skipped.
    Fresh suggestions with nothing to pick share one note, as on Tuesday."""
    out.notes = []
    outcomes = {
        slot: await remind(week, mt, writer, out, approvers, evaluate=evaluate, slot=slot)
        for slot in slots
    }
    await out.flush_notes(week, set(slots) == set(SLOTS))
    return outcomes


async def warn_token_expiry(client: Any | None, channel: str, token: str, dry_run: bool) -> None:
    """Warn #sb-alerts before the MT token runs out (SB-2321). Never fails the run."""
    line = expiry_warning(token)
    if line is None or not channel:
        return
    if dry_run or client is None:
        sys.stdout.write(f"[{channel}] {line}\n")
        return
    try:
        await client.chat_postMessage(channel=channel, text=line)
    except Exception:  # noqa: BLE001 - a warning must never cost the week's post
        log.exception("posting the MT token warning failed")
