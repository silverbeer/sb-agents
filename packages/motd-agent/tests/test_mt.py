from datetime import datetime

import httpx
import pytest
from motd_fakes import DAY, api_match, board, leader_row, leaderboards

from motd_agent.mt import TZ, LiveMotdMt, tomorrow_local
from motw_agent.mt import MtError


def client(handler) -> LiveMotdMt:
    return LiveMotdMt(
        "https://mt.test",
        token="tok",
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


async def test_matches_page_until_total_with_token_and_client_header() -> None:
    rows = [api_match(i, 100 + i, 200 + i) for i in range(1, 8)]
    rows[3]["match_status"] = "cancelled"
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        assert req.headers["Authorization"] == "Bearer tok"
        assert req.headers["X-MT-Client"] == "sb-agents"
        assert req.url.path == "/api/tournaments/9/matches"
        assert req.url.params["on_date"] == DAY.isoformat()
        off = int(req.url.params["offset"])
        page = rows[off : off + 3]  # MT caps the page below our limit
        return httpx.Response(200, json={"matches": page, "total": 7, "limit": 500, "offset": off})

    ms = await client(handler).matches(9, DAY)
    assert [int(r.url.params["offset"]) for r in seen] == [0, 3, 6]
    assert [m.id for m in ms] == [1, 2, 3, 5, 6, 7]  # cancelled left out
    assert ms[0].age_group == "U17" and ms[0].stage_key == "showcase"


async def test_unstaged_matches_have_no_stage() -> None:
    row = api_match(1, 2, 3, stage=None, label=None)

    def handler(req):
        return httpx.Response(200, json={"matches": [row], "total": 1})

    [m] = await client(handler).matches(9, DAY)
    assert m.stage_key is None and m.stage_label is None


async def test_mt_down_is_an_mt_error() -> None:
    def handler(req):
        return httpx.Response(502, text="bad gateway")

    with pytest.raises(MtError):
        await client(handler).matches(9, DAY)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"run": None, "teams": [], "reason": "No run for 2026-27"}),
        httpx.Response(503, json={"detail": "unavailable"}),
    ],
)
async def test_no_power_rating_is_none_not_an_error(response) -> None:
    def handler(req):
        assert req.url.path == "/api/rankings"
        assert dict(req.url.params) == {"age_group": "U17", "league": "Homegrown"}
        return response

    assert await client(handler).rankings("U17", "Homegrown") is None


async def test_reads_tables_filters_and_picks() -> None:
    def handler(req):
        p = req.url.path
        if p == "/api/tournaments/9/filters":
            assert req.url.params["age_group_id"] == "3"
            return httpx.Response(200, json={"conferences": [{"id": 5, "name": "Northeast"}]})
        if p == "/api/table":
            assert dict(req.url.params) == {"age_group_id": "3", "division_id": "5"}
            return httpx.Response(200, json={"standings": [{"team_id": 1}], "coverage": {}})
        assert p == "/api/tournaments/9/motd" and req.url.params["date"] == DAY.isoformat()
        return httpx.Response(200, json={"picks": [{"age_group": "U17", "stage": "showcase"}]})

    mt = client(handler)
    assert await mt.conferences(9, 3) == [{"id": 5, "name": "Northeast"}]
    assert await mt.table(3, 5) == [{"team_id": 1}]
    assert await mt.picks(9, DAY) == [{"age_group": "U17", "stage": "showcase"}]


def test_default_date_is_tomorrow_in_phoenix() -> None:
    # 23:30 Phoenix on Dec 1 is already Dec 2 in UTC; tomorrow is still Dec 2.
    assert tomorrow_local(datetime(2026, 12, 1, 23, 30, tzinfo=TZ)).isoformat() == "2026-12-02"


def test_repr_never_shows_the_token() -> None:
    assert "tok" not in repr(LiveMotdMt("https://mt.test", token="tok"))


async def test_leaderboards_read_with_limit_and_token() -> None:
    body = leaderboards(board("ppg", [leader_row(10, 1, 2.5)]))

    def handler(req):
        assert req.url.path == "/api/leaderboards"
        assert dict(req.url.params) == {"age_group": "U17", "league": "Homegrown", "limit": "50"}
        assert req.headers["Authorization"] == "Bearer tok"
        assert req.headers["X-MT-Client"] == "sb-agents"
        return httpx.Response(200, json=body)

    assert await client(handler).leaderboards("U17", "Homegrown") == body


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"league": "Homegrown", "boards": [], "reason": "No games"}),
        httpx.Response(200, json={"league": "Homegrown", "boards": None, "error": {"kind": "x"}}),
        httpx.Response(400, json={"detail": "unknown league"}),
        httpx.Response(503, json={"detail": "Leaderboards are unavailable right now"}),
        httpx.Response(200, text="not json"),
    ],
)
async def test_no_leaderboards_is_none_not_an_error(response) -> None:
    assert await client(lambda req: response).leaderboards("U17", "Homegrown") is None
