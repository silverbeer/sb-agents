"""The MOTD pitch: facts from placements, a blurb and 3-5 reasons. Deterministic, no model.

Every line is built from a fact this module states from MT's tables (or the Power
Rating), and `check_draft` re-checks the result with motw-agent's grounding rules
(numbers only from cited facts, no absent-as-zero, no uncited superlatives, MT's
length limits) plus the MOTD rules:

- **Never compare conferences.** "better than", "stronger conference", "superior", ...
  are rejected outright: a Fest match is two conferences meeting, not a verdict on them.
- **Showcase is not a knockout.** A showcase-stage match never mentions qualification,
  advancing, knockouts, brackets or seeding. In other stages such talk must cite the
  stage fact.
- **National rank only when MT publishes it.** Text about a national rank must cite a
  `:nat:` fact, and those exist only when the run is national and both teams are
  comparable nationally.
- **Leaderboard ranks are stat-board places, not verdicts.** A team's best top-10 rank
  on a per-match cross-conference board is stated for the league as a whole ("2nd of
  140 in U17 Homegrown for fewest conceded per match"), never as one conference
  against another; at most one per team.
- **Round and Fest form lead when they drove the pick (SB-1998).** "Semifinal" is a
  stage fact, so it may carry progression words. Fest form comes from MT's
  `tournament_form`; a team with none gets no Fest line, never "0 wins at Fest".
- **Unplaced teams have no rank.** A team in no table gets no position fact, so nothing
  about its rank can pass the number check.

motw-agent's `QUALIFICATION` rule is not reused: it treats "Fest" and "Showcase" as
qualification words, which every Fest match is.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from motd_agent.mt import Match
from motd_agent.scoring import (
    ROUND_LABELS,
    FestForm,
    Placement,
    Scored,
    attack_vs_defense,
    both_strong,
    cross,
    round_key,
    stage_kind,
)
from motw_agent.candidates import FACT_KINDS, MotwFact
from motw_agent.writer import (
    BLURB_MAX,
    MAX_REASONS,
    MIN_REASONS,
    NUMBER,
    REASON_MAX,
    SUPERLATIVES,
    ZERO_WORDS,
    Draft,
    Reason,
    Written,
)

log = logging.getLogger("motd_agent")

# Comparing conferences, in any direction.
COMPARISON = re.compile(
    r"\b(?:better|stronger|weaker|tougher|harder|deeper|worse|superior|inferior)\s+than\b|"
    r"\b(?:better|stronger|weaker|tougher|harder|deeper|best|strongest|weakest|toughest)\s+"
    r"(?:conference|league|division|region)s?\b|\bsuperior\b|\binferior\b|\boutclass",
    re.IGNORECASE,
)
# Progression talk: never on a showcase match.
PROGRESSION = re.compile(
    r"qualif|advanc|knock-?outs?|play-?offs?|eliminat|next round|\bprogress|\bberths?\b|"
    r"\bseed(?:ed|ing|s)?\b|\bbrackets?\b|through to|semi-?finals?|quarter-?finals?",
    re.IGNORECASE,
)
NATIONAL = re.compile(r"\bnational(?:ly)?\b", re.IGNORECASE)


@dataclass(frozen=True)
class Pitch:
    """A candidate as the post and the check see it: the scored match and its facts."""

    scored: Scored
    facts: tuple[MotwFact, ...]

    @property
    def match(self) -> Match:
        return self.scored.match


def ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _f(v: float) -> str:
    return f"{v:.2f}"


def national_gate(home: Placement | None, away: Placement | None) -> bool:
    """National ranks may be cited only when MT publishes them and both teams compare."""
    return bool(
        home
        and away
        and home.national_published
        and away.national_published
        and home.comparable_nationally
        and away.comparable_nationally
    )


def short_conference(p: Placement, other: Placement | None = None) -> str:
    """ "Southeast": the conference without its "(Pro Player Pathway)" tail. The league
    ("Homegrown Southeast") only when the other team plays in a different league."""
    name = re.sub(r"\s*\([^)]*\)\s*$", "", p.conference).strip() or p.conference
    if other is not None and other.league != p.league:
        return f"{p.league} {name}"
    return name


# Names that read with "the": "in the Northeast", "in the Mid-Atlantic", not "in the Florida".
_REGION = re.compile(r"^(north|south|east|west)(east|west)?$|^mid-atlantic$", re.I)


def in_conference(p: Placement, other: Placement | None = None) -> str:
    """ "in the Southeast" for a region, "in Florida" for a place."""
    name = short_conference(p, other)
    bare = name.split(" ", 1)[1] if name.split(" ", 1)[0] in ("Homegrown", "Academy") else name
    return f"in the {name}" if _REGION.match(bare) else f"in {name}"


# How each per-match board reads after "for": "2nd of 140 in U17 Homegrown for ...".
LEADER_PHRASES = {
    "ppg": "points per match",
    "gf_pg": "goals per match",
    "ga_pg": "fewest conceded per match",
    "gd_pg": "goal difference per match",
}


def blurb_prefix(m: Match) -> str:
    """ "Pro Player Pathway MOTD: "; plain "MOTD: " for a match with no stage."""
    stage = m.stage_label or (m.stage_key.replace("_", " ").title() if m.stage_key else "")
    return f"{stage} MOTD: " if stage else "MOTD: "


def facts_for(s: Scored) -> tuple[MotwFact, ...]:
    """What may be said about this match, each with an id the reasons cite."""
    m = s.match
    mid = m.id
    out: list[MotwFact] = []

    def add(slug: str, kind: str, text: str, team_id: int | None = None) -> None:
        out.append(MotwFact(id=f"{mid}:{slug}", kind=kind, text=text, team_id=team_id))

    rk = round_key(m)
    if rk and stage_kind(m) != "showcase":
        add("round", "stakes", ROUND_LABELS[rk])
    for slug, text in fest_facts(s):
        add(slug, "form", text)
    if cross(s.home, s.away):
        assert s.home is not None and s.away is not None
        add(
            "xconf",
            "storyline",
            f"Cross-conference: {short_conference(s.home, s.away)} meets "
            f"{short_conference(s.away, s.home)}",
        )
    nat = national_gate(s.home, s.away)
    for side, p, other in (("home", s.home, s.away), ("away", s.away, s.home)):
        if p is None or p.position is None:
            continue
        where = f"{ordinal(p.position)} of {p.table_size} {in_conference(p, other)}"
        if p.position_source == "rating":
            where += " by MT Power Rating"
        stats = (
            f", {_f(p.ppg)} PPG over {p.played} games"
            if p.ppg is not None
            else f" after {p.played} games"
        )
        add(f"pos:{side}", "standings", f"{p.team}: {where}{stats}", p.team_id)
        if p.best_attack and p.gf_pm is not None:
            add(
                f"attack:{side}",
                "standings",
                f"{p.team}: most goals {in_conference(p, other)}, "
                f"{_f(p.gf_pm)} per game over {p.played} games",
                p.team_id,
            )
        if p.best_defense and p.ga_pm is not None:
            add(
                f"defense:{side}",
                "standings",
                f"{p.team}: fewest conceded {in_conference(p, other)}, "
                f"{_f(p.ga_pm)} per game over {p.played} games",
                p.team_id,
            )
        if p.leader is not None and p.leader.board in LEADER_PHRASES:
            lead = p.leader
            add(
                f"lead:{side}",
                "standings",
                f"{p.team}: {ordinal(lead.rank)} of {lead.of} in {lead.age_group} "
                f"{lead.league} for {LEADER_PHRASES[lead.board]}",
                p.team_id,
            )
        if nat and p.national_rank is not None:
            tier = f", tier {p.tier}" if p.tier else ""
            add(
                f"nat:{side}",
                "standings",
                f"{p.team}: #{p.national_rank} nationally in the MT Power Rating{tier}",
                p.team_id,
            )
    stage = m.stage_label or m.stage_key
    if stage:
        group = f", {m.stage_group}" if m.stage_group else ""
        add("stage", "stakes", f"{m.age_group} {stage}{group}")
    for side, p in (("home", s.home), ("away", s.away)):
        if p is not None and p.form:
            add(
                f"form:{side}",
                "form",
                f"{p.team}'s last {len(p.form)} results: {' '.join(p.form)}",
                p.team_id,
            )
    return tuple(out)


def _gd(f: FestForm) -> str:
    return f"{f.gd:+d} GD"


def fest_facts(s: Scored) -> list[tuple[str, str]]:
    """(slug, text) form facts for the Fest form: one line when both sides are strong, else
    one per side that has played. A side with no form gets nothing (absent, not zero)."""
    h, a, m = s.home_form, s.away_form, s.match
    if h is not None and a is not None and h.unbeaten and a.unbeaten:
        return [("fest", f"Both unbeaten at Fest ({h.record} and {a.record})")]
    if both_strong(h, a):
        assert h is not None and a is not None
        text = f"Both in form at Fest ({h.record}, {_gd(h)} and {a.record}, {_gd(a)})"
        return [("fest", text)]
    out: list[tuple[str, str]] = []
    for side, f, name in (("home", h, m.home.name), ("away", a, m.away.name)):
        if f is not None:
            out.append(
                (
                    f"fest:{side}",
                    f"{name} at Fest: {f.record}, {f.gf} scored, {f.ga} conceded",
                )
            )
    return out


def _who(p: Placement | None, other: Placement | None, name: str) -> str:
    """ "Northeast leader X" / "Southeast #3 X" for a placed team; just X otherwise."""
    if p is None or p.position is None:
        return name
    conf = short_conference(p, other)
    rank = "leader" if p.position == 1 else f"#{p.position}"
    return f"{conf} {rank} {name}"


def blurb_for(s: Scored) -> str:
    m = s.match
    h, a = s.home, s.away
    if attack_vs_defense(h, a):
        assert h is not None and a is not None
        att, dfn = (h, a) if h.best_attack and a.best_defense else (a, h)
        assert att.gf_pm is not None and dfn.ga_pm is not None
        # The labels live here only; the reasons state the numbers behind them.
        text = (
            f"{short_conference(att, dfn)}'s top attack, {att.team}, meets "
            f"{short_conference(dfn, att)}'s lockdown defense, {dfn.team}"
        )
        if len(blurb_prefix(m) + text) <= BLURB_MAX:
            return blurb_prefix(m) + text
    if h is None and a is None:
        stage = m.stage_label or m.stage_key or ""
        return f"{m.home.name} vs {m.away.name}, {m.age_group} {stage}".strip()
    verb = "meets" if h is not None and a is not None else "takes on"
    text = blurb_prefix(m) + f"{_who(h, a, m.home.name)} {verb} {_who(a, h, m.away.name)}"
    return text if len(text) <= BLURB_MAX else m.label[:BLURB_MAX]


# Reasons in this order: the round and Fest form (what this Fest is saying), the matchup,
# then each team's standing (its conference table, then its cross-conference
# leaderboard rank), then the stage and season form.
_REASON_ORDER = (
    "round",
    "fest",
    "xconf",
    "attack",
    "defense",
    "pos",
    "lead",
    "nat",
    "stage",
    "form",
)


def _slug(fact_id: str) -> str:
    return fact_id.split(":")[1]


def draft_for(p: Pitch) -> Draft:
    facts = sorted(p.facts, key=lambda f: _REASON_ORDER.index(_slug(f.id)))[:MAX_REASONS]
    reasons = [Reason(text=f.text[:REASON_MAX], kind=f.kind, fact_ids=[f.id]) for f in facts]
    return Draft(blurb=blurb_for(p.scored), reasons=reasons)


def _numbers(text: str) -> set[str]:
    return {n.rstrip("0").rstrip(".") if "." in n else n for n in NUMBER.findall(text)}


def check_draft(p: Pitch, d: Draft) -> list[str]:
    """Every rule the draft breaks. [] = ok."""
    problems: list[str] = []
    m = p.match
    facts = {f.id: f for f in p.facts}
    all_text = " ".join(f.text for f in p.facts)
    showcase = stage_kind(m) == "showcase"
    # Besides facts, the blurb may use the age group, the date and the team names.
    context = _numbers(f"{m.age_group} {m.match_date.day} {m.match_date.year} {m.label}")

    def common(where: str, text: str) -> None:
        if COMPARISON.search(text):
            problems.append(f"{where} compares conferences; say what each team did in its own")
        if showcase and PROGRESSION.search(text):
            problems.append(f"{where} talks qualification/knockouts on a showcase match")

    blurb = d.blurb.strip()
    if not blurb:
        problems.append("blurb is empty")
    elif len(blurb) > BLURB_MAX:
        problems.append(f"blurb is {len(blurb)} characters; max {BLURB_MAX}")
    stray = _numbers(blurb) - _numbers(all_text) - context
    if stray:
        problems.append(f"blurb has numbers no fact states: {sorted(stray)}")
    for word in {w.lower() for w in ZERO_WORDS.findall(blurb)}:
        if word not in all_text.lower():
            problems.append(f"blurb says '{word}' but no fact does")
    if NATIONAL.search(blurb) and not any(":nat:" in f for f in facts):
        problems.append("blurb mentions a national rank MT doesn't publish for this match")
    common("blurb", blurb)

    want_min = min(MIN_REASONS, len(facts)) or 1
    if not want_min <= len(d.reasons) <= MAX_REASONS:
        problems.append(f"write {want_min} to {MAX_REASONS} reasons, not {len(d.reasons)}")
    for i, r in enumerate(d.reasons, 1):
        text, where = r.text.strip(), f"reason {i}"
        if not text:
            problems.append(f"{where} is empty")
            continue
        if len(text) > REASON_MAX:
            problems.append(f"{where} is {len(text)} characters; max {REASON_MAX}")
        if r.kind not in FACT_KINDS:
            problems.append(f"{where}: kind must be one of {', '.join(FACT_KINDS)}")
        cited = [facts[f] for f in r.fact_ids if f in facts]
        if len(cited) != len(r.fact_ids) or not cited:
            problems.append(f"{where} must cite only real fact ids, at least one")
            if not cited:
                continue
        if r.kind not in {f.kind for f in cited}:
            problems.append(f"{where}: kind '{r.kind}' is not the kind of any fact it cites")
        cited_text = " ".join(f.text for f in cited)
        stray = _numbers(text) - _numbers(cited_text)
        if stray:
            problems.append(f"{where} has numbers its cited facts don't state: {sorted(stray)}")
        for word in {w.lower() for w in ZERO_WORDS.findall(text)}:
            if word not in cited_text.lower():
                problems.append(f"{where} says '{word}' but no cited fact does")
        for word in {w.lower() for w in SUPERLATIVES.findall(text)}:
            if word not in cited_text.lower():
                problems.append(f"{where} says '{word}': a ranking no cited fact states")
        if NATIONAL.search(text) and not any(":nat:" in f.id for f in cited):
            problems.append(f"{where} mentions a national rank without citing a ':nat:' fact")
        if (
            not showcase
            and PROGRESSION.search(text)
            and not any(f.id.endswith((":stage", ":round")) for f in cited)
        ):
            problems.append(f"{where} talks progression without citing the stage fact")
        common(where, text)
    return problems


def fallback_draft(p: Pitch) -> Draft:
    """Plain fact texts and a plain blurb: used only if the built draft somehow fails."""
    facts = sorted(p.facts, key=lambda f: _REASON_ORDER.index(_slug(f.id)))[:MAX_REASONS]
    reasons = [Reason(text=f.text[:REASON_MAX], kind=f.kind, fact_ids=[f.id]) for f in facts]
    return Draft(blurb=p.match.label[:BLURB_MAX], reasons=reasons)


def pitch(s: Scored) -> Pitch:
    return Pitch(s, facts_for(s))


def write(p: Pitch) -> Written:
    draft = draft_for(p)
    problems = check_draft(p, draft)
    if problems:
        log.warning("MOTD draft for match %s failed its checks: %s", p.match.id, problems)
        return Written(fallback_draft(p), fallback=True, problems=problems)
    return Written(draft, fallback=False)
