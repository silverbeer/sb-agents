"""MissingTable reads for one Fest day: matches, conference tables, Power Rating,
cross-conference leaderboards, each candidate's Fest form, picks.

Read-only. Every call is logged-in (`MT_MOTD_TOKEN`, the motd-agent service account,
`X-MT-Client: sb-agents`); writing the pick is sb-support's job, with the same token.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import httpx

from motw_agent.mt import CLIENT_HEADER, DEFAULT_API_URL, MtError

log = logging.getLogger("motd_agent")

# The Fest's local time: "tomorrow" and the CronJob's 18:00 are both Phoenix time.
TZ = ZoneInfo("America/Phoenix")
PAGE = 500
LEADERBOARD_LIMIT = 50  # rows per board; only the top 10 are cited
# Not played: never a Match of the Day candidate.
DEAD_STATUSES = frozenset({"cancelled", "canceled", "postponed", "abandoned"})


def tomorrow_local(now: datetime | None = None) -> date:
    return (now or datetime.now(TZ)).astimezone(TZ).date() + timedelta(days=1)


@dataclass(frozen=True)
class Team:
    id: int
    name: str


@dataclass(frozen=True)
class Match:
    """One row of `GET /api/tournaments/{tid}/matches`, as far as MOTD needs it."""

    id: int
    match_date: date
    age_group_id: int
    age_group: str
    home: Team
    away: Team
    stage_key: str | None = None
    stage_label: str | None = None
    stage_group: str | None = None
    stage_competition: bool | None = None
    tournament_round: str | None = None
    tournament_group: str | None = None
    scheduled_kickoff: str | None = None
    match_status: str | None = None

    @property
    def label(self) -> str:
        return f"{self.home.name} vs {self.away.name}"

    @classmethod
    def from_api(cls, row: dict[str, Any]) -> Match:
        def team(raw: Any) -> Team:
            raw = raw or {}
            return Team(int(raw["id"]), str(raw.get("name") or f"team {raw['id']}"))

        age = row.get("age_group") or {}
        return cls(
            id=int(row["id"]),
            match_date=date.fromisoformat(str(row["match_date"])[:10]),
            age_group_id=int(age["id"]),
            age_group=str(age.get("name") or age["id"]),
            home=team(row.get("home_team")),
            away=team(row.get("away_team")),
            stage_key=row.get("stage_key") or None,
            stage_label=row.get("stage_label") or None,
            stage_group=row.get("stage_group") or None,
            stage_competition=row.get("stage_competition"),
            tournament_round=row.get("tournament_round") or None,
            tournament_group=row.get("tournament_group") or None,
            scheduled_kickoff=row.get("scheduled_kickoff") or None,
            match_status=row.get("match_status") or None,
        )


class MotdReader(Protocol):
    async def matches(self, tournament_id: int, day: date) -> list[Match]: ...

    async def conferences(self, tournament_id: int, age_group_id: int) -> list[dict[str, Any]]: ...

    async def table(self, age_group_id: int, conference_id: int) -> list[dict[str, Any]]: ...

    async def rankings(self, age_group: str, league: str) -> dict[str, Any] | None: ...

    async def leaderboards(self, age_group: str, league: str) -> dict[str, Any] | None: ...

    async def picks(self, tournament_id: int, day: date) -> list[dict[str, Any]]: ...

    async def fest_forms(self, match_id: int) -> tuple[Any, Any]: ...


class LiveMotdMt:
    """The real MT REST API."""

    def __init__(
        self,
        api_url: str | None = None,
        token: str | None = None,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_url = (api_url or os.environ.get("MT_API_URL", DEFAULT_API_URL)).rstrip("/")
        self._token = token if token is not None else os.environ.get("MT_MOTD_TOKEN", "")
        self.http = http

    def __repr__(self) -> str:  # never the token
        return f"LiveMotdMt({self.api_url!r})"

    async def _get(self, path: str, params: dict[str, Any]) -> httpx.Response:
        headers = {"X-MT-Client": CLIENT_HEADER}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        url = f"{self.api_url}{path}"
        try:
            if self.http is not None:
                return await self.http.get(url, params=params, headers=headers)
            async with httpx.AsyncClient(timeout=30) as http:
                return await http.get(url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise MtError(f"GET {path}: {type(exc).__name__}: {exc}") from exc

    async def _json(self, path: str, params: dict[str, Any]) -> Any:
        resp = await self._get(path, params)
        if resp.status_code >= 400:
            raise MtError(f"GET {path}: HTTP {resp.status_code}: {resp.text[:300]}")
        try:
            return resp.json()
        except ValueError as exc:
            raise MtError(f"GET {path}: not JSON: {exc}") from exc

    async def matches(self, tournament_id: int, day: date) -> list[Match]:
        """Every match that day, all pages; cancelled/postponed ones left out."""
        path = f"/api/tournaments/{tournament_id}/matches"
        rows: list[dict[str, Any]] = []
        offset = 0
        while True:
            body = await self._json(
                path, {"on_date": day.isoformat(), "limit": PAGE, "offset": offset}
            )
            page = body.get("matches") or []
            rows += page
            offset += len(page)
            if not page or offset >= int(body.get("total") or 0):
                break
        out = []
        for row in rows:
            try:
                m = Match.from_api(row)
            except (KeyError, TypeError, ValueError):
                log.warning("skipping a malformed match row: %s", row.get("id"))
                continue
            if (m.match_status or "").lower() not in DEAD_STATUSES:
                out.append(m)
        return out

    async def conferences(self, tournament_id: int, age_group_id: int) -> list[dict[str, Any]]:
        body = await self._json(
            f"/api/tournaments/{tournament_id}/filters", {"age_group_id": age_group_id}
        )
        return list(body.get("conferences") or [])

    async def table(self, age_group_id: int, conference_id: int) -> list[dict[str, Any]]:
        body = await self._json(
            "/api/table", {"age_group_id": age_group_id, "division_id": conference_id}
        )
        return list(body.get("standings") or [])

    async def rankings(self, age_group: str, league: str) -> dict[str, Any] | None:
        """The Power Rating run, or None when there is none or it can't be read.

        Optional input: no run (the normal state early in a season) and an error both
        mean "score from the tables", never a failed run.
        """
        try:
            body = await self._json("/api/rankings", {"age_group": age_group, "league": league})
        except MtError:
            log.warning("no Power Rating for %s %s", age_group, league, exc_info=True)
            return None
        if not body.get("teams"):
            log.info("no Power Rating run for %s %s: %s", age_group, league, body.get("reason"))
            return None
        return body

    async def leaderboards(self, age_group: str, league: str) -> dict[str, Any] | None:
        """The cross-conference stat boards (SB-1934), or None when there are none or
        they can't be read. Optional input like the Power Rating: never a failed run.
        """
        params = {"age_group": age_group, "league": league, "limit": LEADERBOARD_LIMIT}
        try:
            body = await self._json("/api/leaderboards", params)
        except MtError:
            log.warning("no leaderboards for %s %s", age_group, league, exc_info=True)
            return None
        if not isinstance(body, dict) or body.get("error") or not body.get("boards"):
            reason = body.get("reason") if isinstance(body, dict) else None
            log.info("no leaderboards for %s %s: %s", age_group, league, reason)
            return None
        return body

    async def fest_forms(self, match_id: int) -> tuple[Any, Any]:
        """Each side's raw `tournament_form` from the matchup (SB-1997): (home, away).

        Optional input: null, an absent key (MT before SB-1997, a non-tournament match)
        and a failed read are all (None, None), never a failed run.
        """
        try:
            body = await self._json(f"/api/matches/{match_id}/matchup", {})
        except MtError:
            log.warning("no matchup for match %s", match_id, exc_info=True)
            return None, None
        if not isinstance(body, dict):
            return None, None

        def form(side: str) -> Any:
            raw = body.get(side)
            return raw.get("tournament_form") if isinstance(raw, dict) else None

        return form("home"), form("away")

    async def picks(self, tournament_id: int, day: date) -> list[dict[str, Any]]:
        body = await self._json(f"/api/tournaments/{tournament_id}/motd", {"date": day.isoformat()})
        return list(body.get("picks") or [])
