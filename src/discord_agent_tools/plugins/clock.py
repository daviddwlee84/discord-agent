"""Current time in the agent's time zone (``DAGENT_TIMEZONE``, default UTC)."""

from __future__ import annotations

import os
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from discord_agent_tools.auth import Claims


def now(zone: str | None = None) -> dict:
    name = zone or os.environ.get("DAGENT_TIMEZONE") or "UTC"
    try:
        tz = ZoneInfo(name)
    except ZoneInfoNotFoundError as error:
        raise ValueError(f"unknown time zone {name!r}") from error
    local = datetime.now(tz)
    return {"now": local.isoformat(timespec="seconds"), "weekday": local.strftime("%A"),
            "timezone": name, "utc": datetime.now(ZoneInfo("UTC")).isoformat(timespec="seconds")}


def register(api) -> None:
    @api.tool("clock_now")
    def clock_now(claims: Claims, timezone: str | None = None) -> dict:
        """Current date and time (in the given IANA time zone, else the agent's). Call it
        before answering anything about 'today', 'now' or relative dates."""
        return now(timezone)
