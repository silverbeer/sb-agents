"""Which Fest matches are worth featuring: placement, tiers and the score (SB-1928).

Fest matches are cross-conference. The headline is two teams that are strong in their
own, different conferences meeting: a top-3 team in the Northeast against a top-3 team
in the Southeast, or one conference's best attack against another's best defense.
Conferences are never compared with each other; only a team's standing *in its own
table* counts.

Pure: no I/O. `build_placements` turns MT's tables (and the Power Rating, when there is
a run) into per-team placements; `apply_leaderboards` adds each placed team's best
top-10 cross-conference leaderboard rank; `score` ranks one match; `rank_slots` groups a
day's matches into slots (age group, stage) and orders each.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from motd_agent.mt import Match

# --- weights ------------------------------------------------------------------------
# The tier dominates: TIER_WEIGHT is far larger than anything inside a tier can add up to.
TIER_WEIGHT = 1000.0
TOP_N_PLACE = 3  # "top-3 in their own table"
POSITION_SUM_WEIGHT = 2.0  # per place of the two positions' sum (lower is better)
RELATIVE_POSITION_WEIGHT = 4.0  # per unit of position/table_size, summed (lower is better)
UNPLACED_POSITION = 10  # what an unplaced team counts as in the position sum
NORTHEAST_BONUS = 3.0
STAGE_BONUS = {"knockout": 4.0, "group": 2.0, "showcase": 0.0}
LOW_SAMPLE_GAMES = 4  # fewer games played than this: early-season numbers
LOW_SAMPLE_PENALTY = 5.0  # per low-sample team
RATING_WEIGHT = 4.0  # per team, times its rating normalised 0..1 within its run
MIN_TITLE_GAMES = 4  # games before a team can be its conference's best attack/defense
LEADER_TOP_N = 10  # a cross-conference leaderboard rank is cited when it is this or better
LEADER_BONUS = 1.0  # per team with one: a nudge, worth half a place in the position sum

NORTHEAST_MARKERS = ("northeast", "new england")

# Tiers, best first in the order they rank.
HEADLINE_BOTH = 4  # top-3 vs top-3 cross-conference AND best attack vs best defense
HEADLINE = 3  # either of those
TOP3_VS_PLACED = 2  # a top-3 team vs a placed team from another conference
BOTH_PLACED = 1
OTHER = 0
TIER_LABELS = {
    HEADLINE_BOTH: "top-3 clash + attack vs defense",
    HEADLINE: "headline",
    TOP3_VS_PLACED: "top-3 vs placed",
    BOTH_PLACED: "both placed",
    OTHER: "unplaced",
}


@dataclass(frozen=True)
class Placement:
    """A team's standing in its own conference table at one age group."""

    team_id: int
    team: str
    conference: str
    league: str
    position: int | None  # Power Rating conference_rank when there is one, else the table's
    table_size: int
    played: int = 0
    ppg: float | None = None
    gf_pm: float | None = None
    ga_pm: float | None = None
    form: tuple[str, ...] = ()
    best_attack: bool = False
    best_defense: bool = False
    position_source: str = "table"  # "table" | "rating"
    rating: int | None = None
    rating_norm: float | None = None  # 0..1 within its (age group, league) run
    national_rank: int | None = None
    tier: str | None = None
    comparable_nationally: bool = False
    national_published: bool = False
    leader: Leader | None = None  # best top-10 per-match leaderboard rank, if any

    @property
    def conference_key(self) -> tuple[str, str]:
        return (self.league, self.conference)

    @property
    def conference_label(self) -> str:
        """ "Homegrown Northeast"; a name that already carries its league stays as is."""
        if self.conference.lower().startswith(self.league.lower()):
            return self.conference
        return f"{self.league} {self.conference}"

    @property
    def top3(self) -> bool:
        return self.position is not None and self.position <= TOP_N_PLACE

    @property
    def low_sample(self) -> bool:
        return self.played < LOW_SAMPLE_GAMES

    @property
    def northeast(self) -> bool:
        return any(m in self.conference.lower() for m in NORTHEAST_MARKERS)

    @property
    def relative_position(self) -> float:
        if self.position is None or not self.table_size:
            return 1.0
        return min(self.position / self.table_size, 1.0)


@dataclass(frozen=True)
class Leader:
    """A team's rank on one per-match cross-conference leaderboard (`GET /api/leaderboards`)."""

    board: str  # ppg | gf_pg | ga_pg | gd_pg
    rank: int
    of: int  # the board's ranked_count
    age_group: str
    league: str


Placements = dict[tuple[int, int], Placement]  # (age_group_id, team_id) -> placement


def _num(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _form(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        return tuple(ch for ch in value.upper() if ch in "WDL")
    if isinstance(value, list):
        return tuple(str(v).upper() for v in value if str(v).upper() in ("W", "D", "L"))
    return ()


# A title only means something once most of the table has played: Florida U17 had 3 of 13
# teams on 4+ games, and its "best" defense conceded 2.0 a game.
MIN_TITLE_SHARE = 0.5
# "Lockdown defense" must actually be stingy, whatever the rest of the table did.
LOCKDOWN_MAX_GA = 1.0


def _titles(rows: list[dict[str, Any]]) -> tuple[set[int], set[int]]:
    """Team ids of the table's top attack and lockdown defense (ties: all of them).

    Neither title when fewer than half the table has MIN_TITLE_GAMES; no lockdown
    defense when the stingiest team still concedes more than LOCKDOWN_MAX_GA a game.
    """
    eligible = [r for r in rows if int(r.get("played") or 0) >= MIN_TITLE_GAMES]
    if not rows or len(eligible) < MIN_TITLE_SHARE * len(rows):
        return set(), set()
    attack = [(r, _num(r.get("gf_per_match"))) for r in eligible]
    attack = [(r, v) for r, v in attack if v is not None]
    defense = [(r, _num(r.get("ga_per_match"))) for r in eligible]
    defense = [(r, v) for r, v in defense if v is not None]
    best_a = max((v for _, v in attack), default=None)
    best_d = min((v for _, v in defense), default=None)
    if best_d is not None and best_d > LOCKDOWN_MAX_GA:
        best_d = None
    return (
        {int(r["team_id"]) for r, v in attack if v == best_a},
        {int(r["team_id"]) for r, v in defense if v == best_d},
    )


def build_placements(
    age_group_id: int,
    conferences: list[dict[str, Any]],
    tables: dict[int, list[dict[str, Any]]],
    rankings: dict[str, dict[str, Any] | None] | None = None,
) -> Placements:
    """Placements for one age group from its conference tables (by conference id) and,
    when there is a run, the Power Rating per league (`{league: GET /api/rankings body}`).

    Teams in no table are simply absent: unplaced, and nothing is said about their rank.
    """
    out: Placements = {}
    for conf in conferences:
        rows = tables.get(int(conf["id"])) or []
        attack, defense = _titles(rows)
        for i, row in enumerate(rows, 1):
            tid = int(row["team_id"])
            out.setdefault(
                (age_group_id, tid),
                Placement(
                    team_id=tid,
                    team=str(row.get("team") or tid),
                    conference=str(conf.get("name") or ""),
                    league=str(conf.get("league") or ""),
                    position=i,
                    table_size=len(rows),
                    played=int(row.get("played") or 0),
                    ppg=_num(row.get("points_per_match")),
                    gf_pm=_num(row.get("gf_per_match")),
                    ga_pm=_num(row.get("ga_per_match")),
                    form=_form(row.get("form")),
                    best_attack=tid in attack,
                    best_defense=tid in defense,
                ),
            )
    for league, run in (rankings or {}).items():
        if run:
            _apply_rating(out, age_group_id, league, run)
    return out


def _apply_rating(out: Placements, age_group_id: int, league: str, run: dict[str, Any]) -> None:
    """The Power Rating over the tables: its conference_rank wins over table position."""
    teams = [t for t in run.get("teams") or [] if t.get("team_id") is not None]
    ratings = [int(t["rating"]) for t in teams if t.get("rating") is not None]
    if not ratings:
        return
    lo, hi = min(ratings), max(ratings)
    national = bool((run.get("publication") or {}).get("national"))
    per_conf: dict[str, int] = {}
    for t in teams:
        if t.get("conference"):
            per_conf[t["conference"]] = per_conf.get(t["conference"], 0) + 1
    for t in teams:
        key = (age_group_id, int(t["team_id"]))
        rating = int(t["rating"]) if t.get("rating") is not None else None
        norm = None if rating is None else (1.0 if hi == lo else (rating - lo) / (hi - lo))
        rank = t.get("conference_rank")
        p = out.get(key)
        if p is None:
            if not t.get("conference") or rank is None:
                continue  # rated, but in no conference we can name: leave it unplaced
            p = Placement(
                team_id=int(t["team_id"]),
                team=str(t.get("team") or t["team_id"]),
                conference=str(t["conference"]),
                league=league,
                position=None,
                table_size=per_conf.get(t["conference"], 0),
                played=int(t.get("mp") or 0),
            )
        elif p.league != league:
            continue
        changes: dict[str, Any] = {
            "rating": rating,
            "rating_norm": norm,
            "national_rank": t.get("rank"),
            "tier": t.get("tier"),
            "comparable_nationally": bool(t.get("comparable_nationally")),
            "national_published": national,
        }
        if rank is not None:
            changes |= {"position": int(rank), "position_source": "rating"}
        out[key] = replace(p, **changes)


# Per-match boards only, in the order a tie between two of a team's ranks is settled.
LEADER_BOARDS = ("ppg", "gf_pg", "ga_pg", "gd_pg")


def apply_leaderboards(
    placements: Placements, age_group_id: int, age_group: str, league: str, body: dict[str, Any]
) -> Placements:
    """Each placed team (of this age group and league) with its best top-10 rank on a
    per-match board: the lowest rank, ties to the earlier board in LEADER_BOARDS.

    Teams in no table stay unplaced: a leaderboard row alone places nobody.
    """
    best: dict[int, Leader] = {}
    for board in body.get("boards") or []:
        key = board.get("key")
        if key not in LEADER_BOARDS:
            continue
        of = int(board.get("ranked_count") or 0)
        for r in board.get("rows") or []:
            rank = r.get("rank")
            tid = (r.get("team") or {}).get("id")
            if rank is None or tid is None or not 1 <= int(rank) <= min(LEADER_TOP_N, of):
                continue  # unranked, outside the top 10, or no "of N" to state
            lead = Leader(str(key), int(rank), of, age_group, league)
            old = best.get(int(tid))
            if old is None or (lead.rank, LEADER_BOARDS.index(lead.board)) < (
                old.rank,
                LEADER_BOARDS.index(old.board),
            ):
                best[int(tid)] = lead
    out = dict(placements)
    for tid, lead in best.items():
        p = out.get((age_group_id, tid))
        if p is not None and p.league == league:
            out[(age_group_id, tid)] = replace(p, leader=lead)
    return out


# --- one match ----------------------------------------------------------------------


def stage_kind(m: Match) -> str:
    """showcase | group | knockout. A named competition (AD Cup) is the knockout."""
    names = " ".join(filter(None, (m.stage_key, m.stage_label, m.tournament_round))).lower()
    if "showcase" in names:
        return "showcase"
    round_ = (m.tournament_round or "").lower()
    if m.stage_competition or (round_ and "group" not in round_):
        return "knockout"
    return "group"


def cross(a: Placement | None, b: Placement | None) -> bool:
    return a is not None and b is not None and a.conference_key != b.conference_key


def attack_vs_defense(a: Placement | None, b: Placement | None) -> bool:
    """One conference's best attack against a different conference's best defense."""
    if not cross(a, b):
        return False
    assert a is not None and b is not None
    return (a.best_attack and b.best_defense) or (a.best_defense and b.best_attack)


def top3_clash(a: Placement | None, b: Placement | None) -> bool:
    return cross(a, b) and a is not None and b is not None and a.top3 and b.top3


def tier(a: Placement | None, b: Placement | None) -> int:
    clash, avd = top3_clash(a, b), attack_vs_defense(a, b)
    if clash and avd:
        return HEADLINE_BOTH
    if clash or avd:
        return HEADLINE
    if a is None or b is None:
        return OTHER
    if cross(a, b) and (a.top3 or b.top3):
        return TOP3_VS_PLACED
    return BOTH_PLACED


@dataclass(frozen=True)
class Scored:
    match: Match
    home: Placement | None
    away: Placement | None
    tier: int
    score: float
    combined_ppg: float

    @property
    def sort_key(self) -> tuple[float, float, int]:
        """Best first when sorted ascending: score, then combined PPG, then lower id."""
        return (-self.score, -self.combined_ppg, self.match.id)


def score(m: Match, home: Placement | None, away: Placement | None) -> Scored:
    t = tier(home, away)
    sides = (home, away)
    pos_sum = sum(
        p.position if p is not None and p.position is not None else UNPLACED_POSITION for p in sides
    )
    rel_sum = sum(p.relative_position if p is not None else 1.0 for p in sides)
    within = -POSITION_SUM_WEIGHT * pos_sum - RELATIVE_POSITION_WEIGHT * rel_sum
    if any(p is not None and p.northeast for p in sides):
        within += NORTHEAST_BONUS
    within += STAGE_BONUS[stage_kind(m)]
    within -= LOW_SAMPLE_PENALTY * sum(1 for p in sides if p is not None and p.low_sample)
    within += RATING_WEIGHT * sum(p.rating_norm or 0.0 for p in sides if p is not None)
    within += LEADER_BONUS * sum(1 for p in sides if p is not None and p.leader is not None)
    ppg = sum(p.ppg or 0.0 for p in sides if p is not None)
    return Scored(m, home, away, t, t * TIER_WEIGHT + within, ppg)


# --- slots --------------------------------------------------------------------------

NO_STAGE = "(no stage)"


@dataclass(frozen=True)
class SlotKey:
    """One Match of the Day: an age group and a stage on the day (None: unstaged)."""

    age_group_id: int
    age_group: str
    stage: str | None
    stage_label: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "age_group": self.age_group,
            "age_group_id": self.age_group_id,
            "stage": self.stage,
            "stage_label": self.stage_label,
        }


@dataclass
class Slot:
    key: SlotKey
    ranked: list[Scored] = field(default_factory=list)

    @property
    def size(self) -> int:
        return len(self.ranked)


def slot_key(m: Match) -> SlotKey:
    label = m.stage_label or (m.stage_key.replace("_", " ").title() if m.stage_key else NO_STAGE)
    return SlotKey(m.age_group_id, m.age_group, m.stage_key, label)


def rank_slots(matches: Iterable[Match], placements: Placements) -> list[Slot]:
    """The day's matches grouped by (age group, stage), each slot ranked best first."""
    slots: dict[tuple[int, str | None], Slot] = {}
    for m in matches:
        k = slot_key(m)
        slot = slots.setdefault((k.age_group_id, k.stage), Slot(k))
        slot.ranked.append(
            score(
                m,
                placements.get((m.age_group_id, m.home.id)),
                placements.get((m.age_group_id, m.away.id)),
            )
        )
    for slot in slots.values():
        slot.ranked.sort(key=lambda s: s.sort_key)
    return sorted(slots.values(), key=lambda s: (s.key.age_group, s.key.stage or ""))
