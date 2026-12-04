"""Test doubles for motd-agent: matches, placements, an MT reader and API rows."""

from __future__ import annotations

from datetime import date
from typing import Any

from motd_agent.mt import Match, Team
from motd_agent.scoring import Placement

DAY = date(2026, 12, 2)
U17 = (3, "U17")


def match(
    mid: int,
    home: int,
    away: int,
    *,
    age: tuple[int, str] = U17,
    stage: str | None = "showcase",
    label: str | None = "Showcase",
    competition: bool | None = False,
    round_: str | None = "showcase",
    group: str | None = None,
) -> Match:
    return Match(
        id=mid,
        match_date=DAY,
        age_group_id=age[0],
        age_group=age[1],
        home=Team(home, f"Team {home}"),
        away=Team(away, f"Team {away}"),
        stage_key=stage,
        stage_label=label,
        stage_group=group,
        stage_competition=competition,
        tournament_round=round_,
        scheduled_kickoff="2026-12-02T09:00:00",
    )


def place(
    team_id: int,
    pos: int | None = 1,
    conf: str = "Southeast",
    *,
    league: str = "Homegrown",
    size: int = 10,
    played: int = 8,
    ppg: float | None = 2.0,
    **kw: Any,
) -> Placement:
    return Placement(
        team_id=team_id,
        team=f"Team {team_id}",
        conference=conf,
        league=league,
        position=pos,
        table_size=size,
        played=played,
        ppg=ppg,
        **kw,
    )


def row(team_id: int, *, played: int = 8, ppg: float = 2.0, gf: float = 2.0, ga: float = 1.0):
    """A `GET /api/table` standings row."""
    return {
        "team_id": team_id,
        "team": f"Team {team_id}",
        "played": played,
        "points": int(ppg * played),
        "points_per_match": ppg,
        "gf_per_match": gf,
        "ga_per_match": ga,
        "form": ["W", "D", "W"],
    }


def api_match(mid: int, home: int, away: int, **kw: Any) -> dict[str, Any]:
    """A `GET /api/tournaments/{tid}/matches` row."""
    return {
        "id": mid,
        "match_date": DAY.isoformat(),
        "scheduled_kickoff": "2026-12-02T09:00:00",
        "match_status": kw.get("status", "scheduled"),
        "tournament_group": None,
        "tournament_round": kw.get("round_", "showcase"),
        "age_group": {"id": kw.get("age_id", 3), "name": kw.get("age", "U17")},
        "home_team": {"id": home, "name": f"Team {home}"},
        "away_team": {"id": away, "name": f"Team {away}"},
        "stage_key": kw.get("stage", "showcase"),
        "stage_label": kw.get("label", "Showcase"),
        "stage_group": None,
        "stage_competition": kw.get("competition", False),
    }


def leader_row(team_id: int, rank: int | None, value: float, *, gp: int = 8) -> dict[str, Any]:
    """A `LeaderRow` of `GET /api/leaderboards` (MT mt_tools/leaderboards.py)."""
    return {
        "rank": rank,
        "team": {"id": team_id, "name": f"Team {team_id}"},
        "club_id": None,
        "club_logo_url": None,
        "conference": "Southeast",
        "no_conference": False,
        "gp": gp,
        "w": 5,
        "d": 2,
        "l": 1,
        "value": value,
        "pro_games": None,
    }


def board(key: str, rows: list[dict[str, Any]], ranked_count: int = 140) -> dict[str, Any]:
    """A `Board`: per-match boards are `per_game`; fewest-first boards are `lower`."""
    return {
        "key": key,
        "title": key,
        "variant": "per_game" if key.endswith(("_pg", "ppg")) else "total",
        "better": "lower" if key.startswith("ga") else "higher",
        "rows": rows,
        "unranked_count": 3,
        "ranked_count": ranked_count,
    }


def leaderboards(*boards: dict[str, Any], league: str = "Homegrown") -> dict[str, Any]:
    """A `LeaderboardsResult` body for U17."""
    return {
        "league": league,
        "age_group": {"id": 3, "name": "U17"},
        "season": {"id": 7, "name": "2026-2027"},
        "boards": list(boards),
        "unranked": [],
        "unranked_count": 3,
        "coverage": {
            "teams": 143,
            "matches": 600,
            "conferences": 12,
            "min_gp": 6,
            "competitions_present": ["League"],
            "competitions_absent": ["Flex"],
            "teams_without_conference": 0,
            "matches_without_score": 0,
            "sides_other_age_group": 0,
            "note": "a stat board, not a ranking",
        },
        "reason": None,
        "error": None,
    }


class FakeMt:
    """MT for one day: matches, one conference list per age group, tables, picks."""

    def __init__(
        self,
        matches: list[Match] | Exception | None = None,
        conferences: list[dict[str, Any]] | None = None,
        tables: dict[int, list[dict[str, Any]]] | None = None,
        rankings: dict[str, dict[str, Any] | None] | None = None,
        picks: list[dict[str, Any]] | None = None,
        leaders: dict[str, dict[str, Any] | None] | Exception | None = None,
        forms: dict[int, tuple[Any, Any]] | Exception | None = None,
    ) -> None:
        self._matches = matches or []
        self._conferences = conferences or []
        self._tables = tables or {}
        self._rankings = rankings or {}
        self._picks = picks or []
        self._leaders = leaders or {}
        self._forms = forms or {}
        self.calls: list[tuple[Any, ...]] = []

    async def matches(self, tournament_id: int, day: date) -> list[Match]:
        self.calls.append(("matches", tournament_id, day))
        if isinstance(self._matches, Exception):
            raise self._matches
        return self._matches

    async def conferences(self, tournament_id: int, age_group_id: int) -> list[dict[str, Any]]:
        self.calls.append(("conferences", age_group_id))
        return self._conferences

    async def table(self, age_group_id: int, conference_id: int) -> list[dict[str, Any]]:
        self.calls.append(("table", age_group_id, conference_id))
        return self._tables.get(conference_id, [])

    async def rankings(self, age_group: str, league: str) -> dict[str, Any] | None:
        self.calls.append(("rankings", age_group, league))
        return self._rankings.get(league)

    async def leaderboards(self, age_group: str, league: str) -> dict[str, Any] | None:
        self.calls.append(("leaderboards", age_group, league))
        if isinstance(self._leaders, Exception):
            raise self._leaders
        return self._leaders.get(league)

    async def picks(self, tournament_id: int, day: date) -> list[dict[str, Any]]:
        self.calls.append(("picks", day))
        return self._picks

    async def fest_forms(self, match_id: int) -> tuple[Any, Any]:
        self.calls.append(("fest_forms", match_id))
        if isinstance(self._forms, Exception):
            raise self._forms
        return self._forms.get(match_id, (None, None))


def form_row(w: int, d: int, l: int, gf: int, ga: int) -> dict[str, Any]:  # noqa: E741
    """A matchup side's `tournament_form` (MT SB-1997)."""
    mp = w + d + l
    return {
        "tournament_id": 9,
        "mp": mp,
        "w": w,
        "d": d,
        "l": l,
        "gf": gf,
        "ga": ga,
        "gd": gf - ga,
        "pts": 3 * w + d,
        "ppg": round((3 * w + d) / mp, 2),
        "unbeaten": l == 0,
        "clean_sheets": 0,
        "last": ["W"] * w + ["D"] * d + ["L"] * l,
    }
