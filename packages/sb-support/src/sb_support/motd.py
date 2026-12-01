"""Fest Match of the Day approval (SB-1928): the suggestion contract and the MT write.

Channel-neutral: no Slack types here (`slack_motd.py` is the Slack side). motd-agent
posts one suggestion per slot (age group + stage); its message metadata is the
`MotdSuggestion` below (contract v1, docs/notes/motd-agent.md). An approved pick is
written with guards (match_date, age_group_id, stage), so MT answers 400 when the match
no longer fits the slot: the suggestion is stale, and nothing is written.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlencode

import httpx

log = logging.getLogger("sb_support.motd")

EVENT_TYPE = "motd_suggestion"
CONTRACT_VERSION = 1
DEFAULT_KIND = "storyline"
REASON_MAX, BLURB_MAX, MAX_REASONS = 200, 280, 6
DEFAULT_API_URL = "https://api.missingtable.com"
DEFAULT_WEB_URL = "https://missingtable.com"
DEFAULT_LEAGUE = "Homegrown"  # suggestions posted before SB-1934 carry no slot league


@dataclass(frozen=True)
class MotdReason:
    text: str
    kind: str

    def as_dict(self) -> dict[str, str]:
        return {"text": self.text, "kind": self.kind}


@dataclass(frozen=True)
class MotdCandidate:
    n: int
    match_id: int
    label: str
    blurb: str | None
    reasons: tuple[MotdReason, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "n": self.n,
            "match_id": self.match_id,
            "label": self.label,
            "blurb": self.blurb,
            "reasons": [r.as_dict() for r in self.reasons],
        }


@dataclass(frozen=True)
class MotdSuggestion:
    tournament_id: int
    date: str
    slot: dict[str, Any]  # {age_group, age_group_id, stage, stage_label, league?}
    candidates: tuple[MotdCandidate, ...]
    status: str = "open"  # open | picked | skipped
    extra: dict[str, Any] = field(default_factory=dict)  # picked, by, ...

    @property
    def slot_label(self) -> str:
        """ "U17 · AD Cup" """
        stage = self.slot.get("stage_label") or self.slot.get("stage") or "(no stage)"
        return f"{self.slot.get('age_group', '?')} · {stage}"

    @property
    def league(self) -> str:
        return str(self.slot.get("league") or DEFAULT_LEAGUE)

    def candidate(self, n: int) -> MotdCandidate | None:
        return next((c for c in self.candidates if c.n == n), None)

    def with_status(self, status: str, **extra: Any) -> MotdSuggestion:
        return replace(self, status=status, extra={**self.extra, **extra})

    def to_metadata(self) -> dict[str, Any]:
        payload = {
            **self.extra,
            "v": CONTRACT_VERSION,
            "tournament_id": self.tournament_id,
            "date": self.date,
            "status": self.status,
            "slot": self.slot,
            "candidates": [c.as_dict() for c in self.candidates],
        }
        return {"event_type": EVENT_TYPE, "event_payload": payload}

    @classmethod
    def from_metadata(cls, metadata: dict[str, Any] | None) -> MotdSuggestion | None:
        """The suggestion in a message's metadata, or None (not ours, or malformed)."""
        if not metadata or metadata.get("event_type") != EVENT_TYPE:
            return None
        p = metadata.get("event_payload") or {}
        try:
            if int(p.get("v", 0)) != CONTRACT_VERSION:
                log.warning("motd suggestion contract v%s, expected v%s", p.get("v"), 1)
                return None
            slot = p["slot"]
            if not isinstance(slot, dict) or not slot.get("age_group_id"):
                raise ValueError("slot without age_group_id")
            cands = tuple(
                MotdCandidate(
                    n=int(c["n"]),
                    match_id=int(c["match_id"]),
                    label=str(c.get("label", "")),
                    blurb=c.get("blurb"),
                    reasons=tuple(
                        MotdReason(str(r["text"]), str(r.get("kind") or DEFAULT_KIND))
                        for r in c.get("reasons") or []
                    ),
                )
                for c in p["candidates"]
            )
            known = {"v", "tournament_id", "date", "status", "slot", "candidates"}
            extra = {k: v for k, v in p.items() if k not in known}
            return cls(
                int(p["tournament_id"]),
                str(p["date"]),
                dict(slot),
                cands,
                str(p.get("status", "open")),
                extra,
            )
        except (KeyError, TypeError, ValueError):
            log.warning("malformed motd suggestion metadata", exc_info=True)
            return None


def pick_body(s: MotdSuggestion, c: MotdCandidate) -> dict[str, Any]:
    """The POST body: the pick plus the guards that make MT refuse a stale one."""
    body: dict[str, Any] = {
        "match_id": c.match_id,
        "match_date": s.date,
        "age_group_id": int(s.slot["age_group_id"]),
        "blurb": (c.blurb or "")[:BLURB_MAX],
        "reasons": [{"text": r.text[:REASON_MAX]} for r in c.reasons[:MAX_REASONS]],
    }
    if s.slot.get("stage"):
        body["stage"] = s.slot["stage"]
    return body


class MotdApiError(RuntimeError):
    """MT refused or failed. The message is for logs only, never for users."""


class MotdStale(MotdApiError):
    """MT said 400: the match no longer fits the slot. `detail` is MT's own reason."""

    def __init__(self, detail: str) -> None:
        super().__init__(f"HTTP 400: {detail}")
        self.detail = detail


class MotdApi:
    """POST /api/admin/tournaments/{tid}/motd with MT_MOTD_TOKEN (`manage_motd`)."""

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        http: httpx.AsyncClient | None = None,
        web_url: str | None = None,
    ) -> None:
        self.base_url = (base_url or os.environ.get("MT_API_URL", DEFAULT_API_URL)).rstrip("/")
        self.web_url = (web_url or os.environ.get("MT_WEB_URL") or DEFAULT_WEB_URL).rstrip("/")
        self._token = token if token is not None else os.environ.get("MT_MOTD_TOKEN", "")
        self._http = http

    def __repr__(self) -> str:  # never the token
        return f"MotdApi({self.base_url!r})"

    @property
    def configured(self) -> bool:
        return bool(self._token)

    def match_link(self, match_id: int) -> str:
        return f"{self.base_url}/api/matches/{match_id}"

    def ranking_link(self, age_group: str, league: str) -> str:
        """MT's cross-conference ranking page (MT SB-1933); same shape as motd-agent's."""
        return f"{self.web_url}/ranking?{urlencode({'age': age_group, 'league': league})}"

    async def set_pick(self, s: MotdSuggestion, c: MotdCandidate) -> dict[str, Any]:
        if not self._token:
            raise MotdApiError("MT_MOTD_TOKEN is not set")
        path = f"/api/admin/tournaments/{s.tournament_id}/motd"
        headers = {"Authorization": f"Bearer {self._token}", "X-MT-Client": "sb-agents"}
        try:
            if self._http is not None:
                resp = await self._http.post(
                    f"{self.base_url}{path}", json=pick_body(s, c), headers=headers
                )
            else:
                async with httpx.AsyncClient(timeout=20) as http:
                    resp = await http.post(
                        f"{self.base_url}{path}", json=pick_body(s, c), headers=headers
                    )
        except httpx.HTTPError as exc:
            raise MotdApiError(f"POST {path}: {type(exc).__name__}: {exc}") from exc
        if resp.status_code == 400:
            try:
                body = resp.json()
            except ValueError:
                body = None
            detail = str((body.get("detail") if isinstance(body, dict) else None) or resp.text)
            raise MotdStale(detail[:300])
        if resp.status_code >= 400:
            raise MotdApiError(f"POST {path}: HTTP {resp.status_code}: {resp.text[:300]}")
        try:
            return resp.json()
        except ValueError:  # saved (2xx); the body is only informational
            return {}
