"""Slack side of Fest Match of the Day approval (SB-1928): the suggestion's buttons.

    [Pick #N] ─► approver? ─► POST pick (guards: date, age group, stage)
        ├─ ok ──► message: "✅ Picked #N ..." (buttons stay: picking again replaces),
        │         thread: "✅ Picked #N by @user", sb-notify motd.picked
        ├─ 400 ─► thread: the suggestion is stale, with MT's reason; nothing written
        └─ else ► ephemeral SAVE_FAILED (details in the log)
    [Skip] ─► mark skipped, buttons gone (no MT write)

Stateless like MOTW: the suggestion is read back from the message's metadata. There is
no thread-reply grammar and no overwrite confirmation: a slot has one pick a day, and
approving another candidate simply replaces it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sb_support.motd import MotdApi, MotdApiError, MotdCandidate, MotdStale, MotdSuggestion
from sb_support.slack_motw import SAVE_FAILED

log = logging.getLogger("sb_support.slack_motd")

PICK_ACTION = re.compile(r"^motd_pick_(\d+)$")
SKIP_ACTION = "motd_skip"

NOT_ALLOWED = "Sorry, only Match of the Day approvers can do that."
NOT_CONFIGURED = "Match of the Day writes aren't configured here (no MT token). Nothing was saved."
GONE = "Couldn't find that suggestion any more."

Notify = Callable[..., Any]  # sb_notify.notify's keyword interface


def default_notify(**fields: Any) -> Any:
    from sb_notify import notify

    return notify(**fields)


def stale_text(c: MotdCandidate, detail: str) -> str:
    return (
        f"This suggestion is stale: MissingTable refused #{c.n} ({c.label}): {detail} "
        "Nothing was saved."
    )


@dataclass
class MotdConfig:
    approvers: frozenset[str] = field(default_factory=frozenset)

    @classmethod
    def from_env(cls) -> MotdConfig:
        """MOTD_APPROVERS, or MOTW_APPROVERS when it isn't set."""
        raw = os.environ.get("MOTD_APPROVERS")
        if raw is None:
            raw = os.environ.get("MOTW_APPROVERS", "")
        return cls(approvers=frozenset(a.strip() for a in raw.split(",") if a.strip()))


class MotdSlack:
    def __init__(self, config: MotdConfig, api: MotdApi, notify: Notify = default_notify) -> None:
        self.config, self.api, self.notify = config, api, notify
        if not config.approvers:
            log.warning("MOTD approvers are empty: nobody can approve MOTD picks")

    def allowed(self, user: str | None) -> bool:
        return bool(user) and user in self.config.approvers

    async def fetch(
        self, client: Any, channel: str, ts: str
    ) -> tuple[dict[str, Any], MotdSuggestion] | None:
        resp = await client.conversations_history(
            channel=channel,
            latest=ts,
            oldest=ts,
            inclusive=True,
            limit=1,
            include_all_metadata=True,
        )
        for msg in resp.get("messages", []):
            if msg.get("ts") == ts:
                s = MotdSuggestion.from_metadata(msg.get("metadata"))
                return (msg, s) if s else None
        return None

    @staticmethod
    def _blocks(msg: dict[str, Any], status: str, keep_actions: bool) -> list[dict[str, Any]]:
        """The message's blocks with one status line after the buttons (or instead of them)."""
        line = {
            "type": "context",
            "block_id": "motd_status",
            "elements": [{"type": "mrkdwn", "text": status}],
        }
        out: list[dict[str, Any]] = []
        for b in msg.get("blocks") or []:
            bid = b.get("block_id")
            if bid == "motd_status":
                continue
            if bid == "motd_actions":
                if keep_actions:
                    out.append(b)
                out.append(line)
                continue
            out.append(b)
        return out

    async def _update(
        self,
        client: Any,
        channel: str,
        msg: dict[str, Any],
        s: MotdSuggestion,
        status: str,
        keep_actions: bool,
    ) -> None:
        await client.chat_update(
            channel=channel,
            ts=msg["ts"],
            text=msg.get("text") or "MOTD suggestion",
            blocks=self._blocks(msg, status, keep_actions),
            metadata=s.to_metadata(),
        )

    async def _tell(self, client: Any, channel: str, user: str, text: str) -> None:
        try:
            await client.chat_postEphemeral(channel=channel, user=user, text=text)
        except Exception:  # noqa: BLE001 - an ephemeral is a courtesy
            log.warning("ephemeral to %s failed", user, exc_info=True)

    async def _announce(self, s: MotdSuggestion, c: MotdCandidate) -> None:
        """sb-notify `motd.picked`. Logged on failure; never fails the approval."""
        try:
            await asyncio.to_thread(
                self.notify,
                source="motd-agent",
                kind="motd.picked",
                level="info",
                title=f"{s.slot_label}: {c.label}",
                body=c.blurb or "",
                links=[
                    (f"MT match {c.match_id}", self.api.match_link(c.match_id)),
                    (
                        f"{s.slot.get('age_group', '?')} {s.league} ranking",
                        self.api.ranking_link(str(s.slot.get("age_group", "")), s.league),
                    ),
                ],
            )
        except Exception:  # noqa: BLE001
            log.warning("sb-notify motd.picked failed", exc_info=True)

    async def pick(
        self,
        client: Any,
        channel: str,
        msg: dict[str, Any],
        s: MotdSuggestion,
        c: MotdCandidate,
        user: str,
    ) -> str | None:
        """Write the pick. A user-facing message on failure, None when the message says it."""
        if not self.api.configured:
            log.error("MOTD pick refused: MT_MOTD_TOKEN is not set")
            return NOT_CONFIGURED
        try:
            await self.api.set_pick(s, c)
        except MotdStale as exc:
            log.warning("MOTD pick stale (match %s, %s): %s", c.match_id, s.date, exc.detail)
            await client.chat_postMessage(
                channel=channel, thread_ts=msg["ts"], text=stale_text(c, exc.detail)
            )
            return None
        except MotdApiError:
            log.exception("MOTD write failed (match %s, %s)", c.match_id, s.date)
            return SAVE_FAILED
        log.info(
            "MOTD picked",
            extra={"date": s.date, "slot": s.slot, "match_id": c.match_id, "by": user},
        )
        s2 = s.with_status("picked", picked=c.n, by=user)
        await self._update(
            client, channel, msg, s2, f"✅ Picked #{c.n} ({c.label}) by <@{user}>", True
        )
        await client.chat_postMessage(
            channel=channel, thread_ts=msg["ts"], text=f"✅ Picked #{c.n} by <@{user}>"
        )
        await self._announce(s, c)
        return None

    async def on_action(self, body: dict[str, Any], client: Any) -> None:
        """Every `motd_*` button. Bolt has already acked."""
        action = (body.get("actions") or [{}])[0]
        action_id = action.get("action_id", "")
        user = (body.get("user") or {}).get("id", "")
        channel = (body.get("channel") or {}).get("id", "")
        ts = (body.get("container") or {}).get("message_ts")
        if not self.allowed(user):
            await self._tell(client, channel, user, NOT_ALLOWED)
            return
        found = await self.fetch(client, channel, ts) if ts else None
        if found is None:
            await self._tell(client, channel, user, GONE)
            return
        msg, s = found
        if action_id == SKIP_ACTION:
            s2 = s.with_status("skipped", by=user)
            await self._update(client, channel, msg, s2, f"⏭️ Skipped by <@{user}>", False)
            return
        m = PICK_ACTION.match(action_id)
        c = s.candidate(int(m.group(1))) if m else None
        reply = await self.pick(client, channel, msg, s, c, user) if c else GONE
        if reply:
            await self._tell(client, channel, user, reply)


def register(app: Any, motd: MotdSlack) -> None:
    """Bolt handlers for every MOTD button."""

    async def handler(ack: Any, body: dict[str, Any], client: Any) -> None:
        await ack()
        try:
            await motd.on_action(body, client)
        except Exception:
            log.exception("MOTD action failed")

    for action in (PICK_ACTION, SKIP_ACTION):
        app.action(action)(handler)


__all__ = ["MotdConfig", "MotdSlack", "register"]
