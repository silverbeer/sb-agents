# motd-agent: Fest Match of the Day suggestions (SB-1928)

MLS NEXT Fest 2026 features one Match of the Day (MOTD) per **slot**: an age group and a
stage (`showcase`, `ad_cup`, ...; an unstaged match is its own slot) on a tournament day
(MT SB-1927). motd-agent posts tomorrow's suggestions to **#mt-admin-picks**, one Slack
message per slot; an approver clicks a button and sb-support writes the pick to MT. It is
the MOTW pair ([motw-agent.md](motw-agent.md)) on a daily clock, with no model: drafts are
built from facts by code.

```
k3s CronJob (daily 18:00 Phoenix) ─► motd-agent suggest --tournament 9   (date = tomorrow)
  outside MOTD_ACTIVE_FROM..MOTD_ACTIVE_TO, or no matches → exit 0, nothing posted
  1. GET /api/tournaments/9/matches?on_date=D   (all pages; cancelled/postponed dropped)
  2. GET /api/tournaments/9/motd?date=D          picked slots are left alone
  3. per age group: /filters → conferences, /api/table per conference,
     /api/rankings per league (Power Rating; optional),
     /api/leaderboards per league a team is placed in (optional)
  4. per slot: < 4 matches → a "too few loaded" note; else top 3 → drafts → post
sb-notify: exception → motd.run_failed (error, exit 1); matches but nothing posted →
  motd.no_candidates (warn). Never on --dry-run; a failing notify never fails the run.
```

## Scoring (`scoring.py`, pure)

Fest matches are cross-conference, so a team counts by its standing **in its own table**;
conferences are never compared. Conference identity is `(league, name)`, so Homegrown
Northeast and Academy Northeast are different conferences.

Tiers, best first (the tier dominates: `TIER_WEIGHT` outweighs anything inside one):

| Tier | Match |
|---|---|
| 4 | top-3 vs top-3 cross-conference **and** best attack vs best defense |
| 3 | top-3 vs top-3 cross-conference, **or** one conference's best attack (highest `gf_per_match`) vs another's best defense (lowest `ga_per_match`); titles need ≥ 4 games, ties all qualify |
| 2 | a top-3 team vs a placed team from another conference |
| 1 | both teams placed (incl. a same-conference top-3 clash) |
| 0 | anything else (an unplaced team: no table row) |

Inside a tier: lower position sum (unplaced = 10) and lower relative position
(position / table size); +Northeast bonus (a conference named Northeast or New England,
either league, Pro Player Pathway included); stage bonus knockout > group > showcase
(knockout = `stage_competition` or a round that isn't group/showcase); −penalty per team
with < 4 games; + Power Rating (each team's rating normalised 0..1 in its run); +a small
nudge per team in a leaderboard top 10 (below). Ties: higher combined PPG, then lower
match id. Weights are named constants at the top.

**Leaderboards** (`GET /api/leaderboards?age_group=&league=&limit=50`, SB-1934), once per
age group and league a team is placed in: each placed team keeps its best top-10 rank on
a per-match board (`ppg`, `gf_pg`, `ga_pg`, `gd_pg`; ties to that order), with the
board's `ranked_count` as the "of N". No boards, an error or a malformed body → no
leaderboard facts, never a failed run (logged). `LEADER_BONUS` (1.0 per team) is half a
place in the position sum: far below a tier.

**Power Rating** (`GET /api/rankings?age_group=&league=`), once per age group and league:
no run (`teams: []`, the state for 2026-27 so far) or an error → tables only, no alert.
With a run, its `conference_rank` replaces the table position, and a national rank may be
cited only when `publication.national` is true and both teams are `comparable_nationally`.

## The writer (`writer.py`, deterministic)

Facts per match, each with an id the reasons cite: `xconf` (which conferences meet),
`pos:<side>` ("Metropolitan Oval: 1st of 19 in Homegrown Northeast, 2.78 PPG over 9
games"), `attack`/`defense`, `lead` ("Metropolitan Oval: 2nd of 140 in U17 Homegrown
for fewest conceded per match"; at most one per team, its best board), `nat` (gated as
above), `stage`, `form`. Reasons follow that order, so in a headline match the title
facts can crowd `lead` out of the 5. The blurb is
"Northeast leader X meets Southeast #3 Y", or the attack/defense line; reasons are the
fact texts (3-5). An unplaced team gets no position fact, so nothing about its rank can
be said.

`check_draft` reuses motw-agent's rules (numbers only from cited facts, no
absent-as-zero, no uncited superlatives, MT's length limits) and adds: no conference
comparisons ("better than", "stronger conference", "superior", ...); a showcase match
never talks qualification/advancing/knockouts/brackets/seeding, and elsewhere that talk
must cite the stage fact; "national" only with a `:nat:` fact. motw's `QUALIFICATION`
rule is not reused: it treats "Fest" and "Showcase" as qualification words.

## The message and its metadata (contract with sb-support)

Header "U17 · Showcase — Wed Dec 2", "Top 3 from 141 Showcase matches at U17.", per
candidate `motd_cand_<n>` + `motd_draft_<n>`, then `motd_actions`: `motd_pick_<n>`
(value "n") and `motd_skip`, then "Data: cross-conference leaders → Ranking", a link to
`{MT_WEB_URL}/ranking?age=<age group>&league=<league>` (MT SB-1933). The league is the
top candidate's when both its placed teams share one, else Homegrown.

```json
{"event_type": "motd_suggestion",
 "event_payload": {"v": 1, "tournament_id": 9, "date": "2026-12-02", "status": "open",
   "slot": {"age_group": "U17", "age_group_id": 3, "stage": "showcase", "stage_label": "Showcase",
            "league": "Homegrown"},
   "candidates": [{"n": 1, "match_id": 4096, "label": "A vs B", "blurb": "...",
                   "reasons": [{"text": "...", "kind": "standings"}]}]}}
```

Change it in both packages and bump `v` when the change isn't backward compatible;
`tests/test_motd_contract.py` holds them together. `slot.league` (SB-1934) was additive,
so `v` stayed 1: sb-support reads a suggestion without it as Homegrown.

## Approval: sb-support (`motd.py`, `slack_motd.py`)

Buttons only (no thread grammar). Approver check: `MOTD_APPROVERS`, else `MOTW_APPROVERS`.
A pick is `POST /api/admin/tournaments/{tid}/motd` with `{match_id, match_date,
age_group_id, stage, blurb, reasons: [{text}]}`; the date/age group/stage are guards.

- ok → the message gets "✅ Picked #N (A vs B) by @user" (buttons stay: picking another
  candidate replaces the slot's pick, no confirmation), a thread reply, and sb-notify
  `motd.picked` (title "U17 · AD Cup: A vs B", the blurb, links to the match and the
  slot's ranking page). A notify failure is logged only.
- 400 → a thread reply: the suggestion is stale, with MT's reason. Nothing written, no
  retry, the message stays open.
- other errors → the generic "Couldn't save the pick" ephemeral; details in the log.
- no `MT_MOTD_TOKEN` → "MOTD writes aren't configured" to the approver.
- Skip → "⏭️ Skipped", buttons gone, no MT write.

## Ops

```bash
op run --env-file=.env.op --env-file=.env.motd.op -- \
  uv run motd-agent suggest --tournament 9 --date 2026-12-02 --dry-run
```

| Env | Source |
|---|---|
| `MT_MOTD_TOKEN` | `op://agents/mt-motd-agent/token` (`manage_motd`; reads and writes). Secret `motd-writer` from `k3s/motd-token.sh` |
| `SLACK_BOT_TOKEN` | sb-support's bot; Secret `motw-agent` |
| `MOTD_SLACK_CHANNEL`, `MOTD_APPROVERS` | ConfigMap `motd-agent` (created by hand; `deploy.sh` applies the CronJob only once it exists) |
| `MOTD_ACTIVE_FROM` / `MOTD_ACTIVE_TO` | in the CronJob: `2026-12-01` / `2026-12-12` |
| `SB_NOTIFY_CONFIG` | `/etc/sb-notify/config.toml` from the optional ConfigMap `sb-notify` (key `config.toml`); webhook env vars it names from the optional Secret `sb-notify`. Missing → notify logs and drops |
| `MT_API_URL` | optional, default `https://api.missingtable.com` |
| `MT_WEB_URL` | optional, default `https://missingtable.com` (the ranking link; both packages) |

```bash
kubectl --context rancher-desktop -n sb-agents create configmap motd-agent \
  --from-literal=MOTD_SLACK_CHANNEL=C0XXXXXXX --from-literal=MOTD_APPROVERS=U0XXXXXXX
kubectl --context rancher-desktop -n sb-agents create configmap sb-notify \
  --from-file=config.toml=$HOME/.config/sb-notify/config.toml
make deploy-apply
kubectl --context rancher-desktop -n sb-agents create job motd-test --from=cronjob/motd-agent-suggest
```

`sb-notify` is a git dependency (`v0.2.0` tag), so the image's build stage installs git.

**Manual fallback** (agent down, slot too small): `mt tournament motd candidates` to see
the ranked options, `mt tournament motd set` to pick.

TODO: a post-run eval like motw's `motw-agent-posted` (sb-evals). Not done: the drafts
are deterministic and `check_draft` already gates them; an LLM judge would add cost and
little signal until there is a model writer.
