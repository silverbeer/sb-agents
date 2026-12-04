"""One day's run: read the matches, rank each slot, post one Slack message per slot.

    matches that day? no → nothing (exit 0, no post, no alert)
    per age group: conference tables (+ Power Rating per league, when there is a run;
                   + cross-conference leaderboards per placed league, when MT has them)
    finals → never offered: MT features each one itself (SB-1989, `auto: true` picks)
    per candidate in an unpicked slot: both teams' Fest form (matchup, SB-1997)
    per slot (age group, stage):
        picked already (a stored pick; an auto final doesn't count) → leave it alone
        < MIN_CANDIDATES matches → a `too_few_loaded` note, no buttons
        else → top 3, deterministic drafts, a suggestion with buttons

Wrapped for alerts (sb-notify): any exception (MT unreachable, Slack down) →
`motd.run_failed` (error) and exit 1; matches but nothing posted → `motd.no_candidates`
(warn). Never on --dry-run, and a failing notify never fails the run.

Never writes to MT. The pick is made in Slack and written by sb-support.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable
from datetime import date
from typing import Any, Literal

from motd_agent.mt import Match, MotdReader
from motd_agent.scoring import (
    FestForm,
    Forms,
    Placements,
    Slot,
    SlotKey,
    apply_leaderboards,
    build_placements,
    rank_slots,
    slot_key,
)
from motd_agent.slack_post import (
    MIN_CANDIDATES,
    TOP_N,
    suggestion_message,
    too_few_message,
)
from motd_agent.writer import pitch, write
from motw_agent.run import Out

log = logging.getLogger("motd_agent")

SOURCE = "motd-agent"
Outcome = Literal["posted", "already_picked", "too_few_loaded"]
Notify = Callable[..., Any]  # sb_notify.notify's keyword interface
FORM_CONCURRENCY = 4  # matchup reads in flight at once


def default_notify(**fields: Any) -> Any:
    from sb_notify import notify

    return notify(**fields)


async def safe_notify(notify: Notify, **fields: Any) -> None:
    """Send an alert; a failure here is logged and never raised (the run's outcome stands)."""
    try:
        await asyncio.to_thread(notify, source=SOURCE, **fields)
    except Exception:  # noqa: BLE001 - alerting must not break the job
        log.warning("sb-notify %s failed", fields.get("kind"), exc_info=True)


async def placements_for(mt: MotdReader, tournament_id: int, matches: list[Match]) -> Placements:
    """Placements for every age group playing that day; the Power Rating once per league,
    the leaderboards once per league a team is placed in."""
    out: Placements = {}
    ages = {m.age_group_id: m.age_group for m in matches}
    for age_id, age in sorted(ages.items()):
        confs = await mt.conferences(tournament_id, age_id)
        tables = {int(c["id"]): await mt.table(age_id, int(c["id"])) for c in confs}
        leagues = sorted({str(c["league"]) for c in confs if c.get("league")})
        rankings = {league: await mt.rankings(age, league) for league in leagues}
        placed = build_placements(age_id, confs, tables, rankings)
        for league in sorted({p.league for p in placed.values() if p.league}):
            placed = await _with_leaders(mt, placed, age_id, age, league)
        out |= placed
    return out


async def _with_leaders(
    mt: MotdReader, placed: Placements, age_id: int, age: str, league: str
) -> Placements:
    """Leaderboard ranks are extra facts: no boards, or bad ones, leave placements as is."""
    try:
        body = await mt.leaderboards(age, league)
        return apply_leaderboards(placed, age_id, age, league, body) if body else placed
    except Exception:  # noqa: BLE001 - optional input must not fail the run
        log.warning("leaderboards for %s %s skipped", age, league, exc_info=True)
        return placed


async def forms_for(mt: MotdReader, matches: Iterable[Match]) -> Forms:
    """Both teams' Fest form per match. Unreadable form is None: unknown, not zero."""
    gate = asyncio.Semaphore(FORM_CONCURRENCY)

    async def one(m: Match) -> tuple[int, tuple[FestForm | None, FestForm | None]]:
        async with gate:
            try:
                home, away = await mt.fest_forms(m.id)
            except Exception:  # noqa: BLE001 - optional input must not fail the run
                log.warning("Fest form for match %s skipped", m.id, exc_info=True)
                return m.id, (None, None)
        return m.id, (FestForm.from_api(home), FestForm.from_api(away))

    return dict(await asyncio.gather(*(one(m) for m in matches)))


def auto_featured(picks: list[dict[str, Any]]) -> set[int]:
    """Match ids MT features itself (cup finals, SB-1989)."""
    return {
        int(mid)
        for p in picks
        if p.get("auto") and (mid := (p.get("match") or {}).get("id")) is not None
    }


def offerable(m: Match, featured: set[int]) -> bool:
    """Not a final: MT already shows every final, so a pick spent on one is wasted."""
    return m.id not in featured and (m.tournament_round or "").lower() != "final"


def is_picked(key: SlotKey, picks: list[dict[str, Any]]) -> bool:
    """A stored pick fills the slot; an auto-featured final doesn't (SB-1998)."""
    for p in picks:
        if p.get("auto"):
            continue
        same_age = (
            p.get("age_group_id") == key.age_group_id
            if p.get("age_group_id") is not None
            else p.get("age_group") == key.age_group
        )
        if same_age and (p.get("stage") or None) == key.stage:
            return True
    return False


async def suggest_slot(tournament_id: int, day: date, slot: Slot, out: Out) -> Outcome:
    if slot.size < MIN_CANDIDATES:
        await out.post(**too_few_message(day, slot))
        return "too_few_loaded"
    pitches = [pitch(s) for s in slot.ranked[:TOP_N]]
    written = [(p, write(p)) for p in pitches]
    await out.post(**suggestion_message(tournament_id, day, slot, written))
    return "posted"


async def suggest_day(
    tournament_id: int, day: date, mt: MotdReader, out: Out
) -> dict[SlotKey, Outcome]:
    """Every slot's outcome; {} when there are no matches that day."""
    matches = await mt.matches(tournament_id, day)
    if not matches:
        log.info("motd-agent: no matches on %s; nothing to do", day)
        return {}
    picks = await mt.picks(tournament_id, day)
    featured = auto_featured(picks)
    placements = await placements_for(mt, tournament_id, matches)
    candidates = [m for m in matches if offerable(m, featured)]
    forms = await forms_for(mt, [m for m in candidates if not is_picked(slot_key(m), picks)])
    outcomes: dict[SlotKey, Outcome] = {}
    for slot in rank_slots(candidates, placements, forms):
        if is_picked(slot.key, picks):
            log.info("motd-agent: %s %s already picked", slot.key.age_group, slot.key.stage_label)
            outcomes[slot.key] = "already_picked"
            continue
        outcomes[slot.key] = await suggest_slot(tournament_id, day, slot, out)
    return outcomes


def in_window(day: date, active_from: date | None, active_to: date | None) -> bool:
    return (active_from is None or day >= active_from) and (active_to is None or day <= active_to)


async def run(
    tournament_id: int,
    day: date,
    mt: MotdReader,
    out: Out,
    *,
    notify: Notify = default_notify,
    dry_run: bool = False,
    active_from: date | None = None,
    active_to: date | None = None,
) -> int:
    """The CronJob's whole run; returns the exit status."""
    if not in_window(day, active_from, active_to):
        log.info(
            "motd-agent: %s is outside the active window %s..%s; nothing to do",
            day,
            active_from or "",
            active_to or "",
        )
        return 0
    try:
        outcomes = await suggest_day(tournament_id, day, mt, out)
    except Exception as exc:
        log.exception("motd-agent failed for %s", day)
        if not dry_run:
            await safe_notify(
                notify,
                kind="motd.run_failed",
                level="error",
                title=f"motd-agent failed for {day.isoformat()}",
                body=f"{type(exc).__name__}: {exc}"[:500],
            )
        return 1
    for key, o in outcomes.items():
        log.info("motd-agent %s %s: %s", key.age_group, key.stage_label, o)
    if outcomes and "posted" not in outcomes.values() and not dry_run:
        counts = {o: list(outcomes.values()).count(o) for o in set(outcomes.values())}
        await safe_notify(
            notify,
            kind="motd.no_candidates",
            level="warn",
            title=f"motd-agent posted no suggestions for {day.isoformat()}",
            body=", ".join(f"{n} {o}" for o, n in sorted(counts.items())) + " slots",
        )
    return 0
