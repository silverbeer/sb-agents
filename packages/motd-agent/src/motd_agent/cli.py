"""`motd-agent suggest --tournament 9 [--date YYYY-MM-DD] [--dry-run]`.

The k3s CronJob (daily 18:00 Phoenix, for tomorrow), or by hand:

    op run --env-file=.env.op --env-file=.env.motd.op -- \
        uv run motd-agent suggest --tournament 9 --date 2026-12-02 --dry-run

`MOTD_ACTIVE_FROM` / `MOTD_ACTIVE_TO` (ISO dates, optional) bound the days it acts on,
so the CronJob is a no-op outside the Fest. Exit 0 for every expected outcome (posted,
picked already, no matches, outside the window), 1 when MT or Slack failed.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from datetime import date

from motd_agent.mt import LiveMotdMt, tomorrow_local
from motd_agent.run import run
from motw_agent.run import Out
from sb_obs import setup_telemetry

log = logging.getLogger("motd_agent")
RUN_HINT = "op run --env-file=.env.op --env-file=.env.motd.op -- uv run motd-agent ..."


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="motd-agent", description="Fest Match of the Day suggestions")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("suggest", help="post the day's candidates, one message per slot")
    s.add_argument("--tournament", type=int, required=True, help="MT tournament id")
    s.add_argument("--date", help="YYYY-MM-DD (default: tomorrow, America/Phoenix)")
    s.add_argument("--dry-run", action="store_true", help="print Slack messages, post none")
    return p


def _env_date(name: str) -> date | None:
    value = os.environ.get(name, "").strip()
    return date.fromisoformat(value) if value else None


async def _main(args: argparse.Namespace) -> int:
    day = date.fromisoformat(args.date) if args.date else tomorrow_local()
    client = None
    token = os.environ.get("SLACK_BOT_TOKEN", "")
    if token and not args.dry_run:
        from slack_sdk.web.async_client import AsyncWebClient

        client = AsyncWebClient(token=token)
    channel = os.environ.get("MOTD_SLACK_CHANNEL", "").strip()
    out = Out(client, channel, dry_run=args.dry_run)
    return await run(
        args.tournament,
        day,
        LiveMotdMt(),
        out,
        dry_run=args.dry_run,
        active_from=_env_date("MOTD_ACTIVE_FROM"),
        active_to=_env_date("MOTD_ACTIVE_TO"),
    )


def main(argv: list[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    telemetry = setup_telemetry("motd-agent")
    required = ["MT_MOTD_TOKEN"]
    if not args.dry_run:
        required += ["SLACK_BOT_TOKEN", "MOTD_SLACK_CHANNEL"]
    missing = [k for k in required if not os.environ.get(k)]
    if missing:
        raise SystemExit(f"missing env: {', '.join(missing)}. Run via: {RUN_HINT}")
    try:
        code = asyncio.run(_main(args))
    except Exception:  # bad --date or env date: run() itself alerts on everything else
        log.exception("motd-agent %s failed", args.command)
        code = 1
    finally:
        telemetry.shutdown()
    raise SystemExit(code)
