import base64
import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import httpx2
import pytest
from mcp.server.mcpserver import MCPServer

from motw_agent import fixtures
from motw_agent.mt import LiveMt, MtError, expiry_warning, token_expiry, token_reason

WEEK = date(2026, 11, 9)


def rest(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_current_pick_reads_the_week_and_treats_null_as_unpicked() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"week_start": "2026-11-09", "motw": None})

    async with rest(handler) as http:
        mt = LiveMt(api_url="https://mt.test/", http=http)
        assert await mt.current_pick(WEEK) is None
    assert str(seen[0].url) == "https://mt.test/api/motw?week_start=2026-11-09"


async def test_current_pick_failure_is_an_mt_error() -> None:
    async with rest(lambda r: httpx.Response(502)) as http:
        with pytest.raises(MtError):
            await LiveMt(api_url="https://mt.test", http=http).current_pick(WEEK)


class StubMcp:
    def __init__(self, result: Any) -> None:
        self.calls: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        server = MCPServer("stub-mt-mcp")

        @server.tool()
        def suggest_motw_candidates(week: str | None = None, limit: int = 5) -> dict[str, Any]:
            """This week's MOTW candidates."""
            self.calls.append({"week": week, "limit": limit})
            if isinstance(result, Exception):
                raise result
            return result

        self.server = server
        inner = server.streamable_http_app(streamable_http_path="/mcp/")

        async def spy(scope: dict, receive: Callable, send: Callable) -> None:
            if scope["type"] == "http":
                self.headers.append({k.decode(): v.decode() for k, v in scope["headers"]})
            await inner(scope, receive, send)

        self.app = spy

    def factory(self, headers=None, timeout=None, auth=None) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app),
            headers=headers,
            timeout=timeout,
            auth=auth,
        )


def payload() -> dict[str, Any]:
    return fixtures.result("top-clash", "low-sample").model_dump(mode="json")


async def test_candidates_come_from_mt_mcp_as_the_read_account() -> None:
    stub = StubMcp(payload())
    mt = LiveMt(mcp_url="http://127.0.0.1:8000/mcp/", token="tok", mcp_http_factory=stub.factory)
    async with stub.server.session_manager.run():
        result = await mt.candidates(WEEK)
    assert [c.match_id for c in result.candidates or []] == [4096, 5120]
    assert result.candidates[0].fact("4096:gap") is not None
    assert stub.calls == [{"week": "2026-11-09", "limit": 5}]
    assert stub.headers[0]["authorization"] == "Bearer tok"
    assert stub.headers[0]["x-mt-client"] == "sb-agents"


async def test_a_tool_error_is_an_mt_error() -> None:
    stub = StubMcp(RuntimeError("boom"))
    mt = LiveMt(mcp_url="http://127.0.0.1:8000/mcp/", token="tok", mcp_http_factory=stub.factory)
    async with stub.server.session_manager.run():
        with pytest.raises(MtError):
            await mt.candidates(WEEK)


def test_unknown_fields_from_mt_are_ignored() -> None:
    from motw_agent.candidates import CandidatesResult

    data = payload() | {"weights": {"quality": 0.4}, "something_new": 1}
    data["candidates"][0]["new_field"] = "x"
    assert CandidatesResult.model_validate(data).candidates


# --- slots (SB-1640) ---------------------------------------------------------------

from motw_agent.mt import SLOTS, Slot, slot_pick  # noqa: E402


def test_seven_slots_and_no_pathway_u15() -> None:
    assert len(SLOTS) == 7
    assert Slot("pathway", "U15") not in SLOTS
    assert [s.label for s in SLOTS if s.pool == "pathway"] == [
        "U16 Pro Pathway",
        "U17 Pro Pathway",
        "U19 Pro Pathway",
    ]


def test_slot_parse() -> None:
    assert Slot.parse("U16") == Slot("main", "U16")
    assert Slot.parse("pathway:U17") == Slot("pathway", "U17")


def test_slot_pick_reads_the_slot_and_tolerates_an_old_mt() -> None:
    body = {
        "motw": {"match": {"id": 1}},
        "picks": [
            {"pool": "main", "age_group": "U15", "match": {"id": 1}},
            {"pool": "pathway", "match": {"id": 3, "age_group_name": "U16"}},
        ],
    }
    assert slot_pick(body, Slot("pathway", "U16"))["match"]["id"] == 3
    assert slot_pick(body, Slot("main", "U16")) is None
    assert slot_pick({"motw": {"match": {"id": 9}}}, Slot("main", "U16"))["match"]["id"] == 9


# --- the MT token's expiry (SB-2321) ---------------------------------------------------

NOW = datetime(2027, 1, 20, 12, 0, tzinfo=UTC)


def jwt(exp: datetime) -> str:
    """A token shaped like MT's: only the claims matter, the signature is never checked here."""

    def part(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{part({'alg': 'HS256'})}.{part({'exp': int(exp.timestamp()), 'aud': 'mt-ai-api'})}.sig"


@pytest.mark.parametrize("token", ["", "opaque", "a.b.c", "a.e30.c"])
def test_a_token_without_a_readable_exp_has_no_expiry(token: str) -> None:
    assert token_expiry(token) is None
    assert token_reason(token, NOW) is None
    assert expiry_warning(token, NOW) is None


def test_an_expired_token_is_the_reason() -> None:
    reason = token_reason(jwt(datetime(2026, 12, 2, 15, 11, tzinfo=UTC)), NOW)
    assert reason is not None and "MT token expired 2026-12-02" in reason
    assert "Rotating the MT token" in reason
    assert token_reason(jwt(NOW + timedelta(days=1)), NOW) is None


@pytest.mark.parametrize(
    ("exp", "expected"),
    [
        (NOW + timedelta(days=8), None),
        (NOW + timedelta(days=5, hours=1), "expires 2027-01-25 13:00 UTC, in 5 days"),
        (NOW + timedelta(days=1, hours=1), "in 1 day."),
        (NOW + timedelta(hours=3), "today"),
        (NOW - timedelta(days=1), "expired 2027-01-19 12:00 UTC"),
    ],
)
def test_expiry_warning_window(exp: datetime, expected: str | None) -> None:
    line = expiry_warning(jwt(exp), NOW)
    if expected is None:
        assert line is None
    else:
        assert line is not None and expected in line and "Rotating the MT token" in line


async def test_an_mt_failure_with_an_expired_token_carries_the_reason() -> None:
    def broken(**_: Any) -> Any:
        raise RuntimeError("401")

    token = jwt(datetime(2026, 12, 2, tzinfo=UTC))
    mt = LiveMt(mcp_url="http://127.0.0.1:8000/mcp/", token=token, mcp_http_factory=broken)
    with pytest.raises(MtError) as caught:
        await mt.candidates(WEEK)
    assert caught.value.reason is not None and "expired 2026-12-02" in caught.value.reason
    assert token not in str(caught.value)


async def test_an_mt_failure_with_a_good_token_has_no_reason() -> None:
    def broken(**_: Any) -> Any:
        raise RuntimeError("down")

    mt = LiveMt(token=jwt(datetime(2099, 1, 1, tzinfo=UTC)), mcp_http_factory=broken)
    with pytest.raises(MtError) as caught:
        await mt.candidates(WEEK)
    assert caught.value.reason is None
