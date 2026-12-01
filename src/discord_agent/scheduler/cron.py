"""Schedule specifications and their next run times.

Kinds:
  cron       a 5-field cron expression in a time zone ("0 9 * * 1-5")
  interval   every N seconds/minutes/hours/days ("30m", "2h", "1d")
  once       one instant: ISO date/time (in the time zone) or relative ("in 2h")
  remind     like once/cron, but posts the text itself without the model
  heartbeat  an interval whose answer is posted only when there is something to report
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cronsim import CronSim, CronSimError

KINDS = ("cron", "interval", "once", "remind", "heartbeat")
UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$", re.IGNORECASE)
RELATIVE = re.compile(r"^\s*in\s+(.+)$", re.IGNORECASE)


class ScheduleError(ValueError):
    pass


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except ZoneInfoNotFoundError as error:
        raise ScheduleError(f"unknown time zone {name!r}") from error


def duration(text: str) -> float:
    """'90s', '30m', '2h', '1d', '1w' (or a bare number of seconds) as seconds."""
    text = str(text).strip()
    if text.isdigit():
        return float(text)
    match = DURATION.match(text)
    if not match:
        raise ScheduleError(f"not a duration: {text!r} (use e.g. 30m, 2h, 1d)")
    return float(match.group(1)) * UNITS[match.group(2).lower()]


def instant(text: str, tz: str, now: float) -> float:
    """An ISO date/time (naive values in ``tz``) or 'in <duration>' as a timestamp."""
    relative = RELATIVE.match(str(text))
    if relative:
        return now + duration(relative.group(1))
    try:
        moment = datetime.fromisoformat(str(text).strip())
    except ValueError as error:
        raise ScheduleError(f"not a date/time: {text!r} (use ISO like 2026-12-03 09:00, "
                            f"or 'in 2h')") from error
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=zone(tz))
    return moment.timestamp()


def validate_cron(expr: str) -> None:
    try:
        CronSim(expr, datetime.now(UTC))
    except (CronSimError, ValueError) as error:
        raise ScheduleError(f"bad cron expression {expr!r}: {error}") from error


def next_cron(expr: str, tz: str, after: float) -> float:
    local = datetime.fromtimestamp(after, zone(tz))
    try:
        return next(CronSim(expr, local)).timestamp()
    except (CronSimError, ValueError, StopIteration) as error:
        raise ScheduleError(f"bad cron expression {expr!r}: {error}") from error


def spec_kind(kind: str, spec: str) -> str:
    """How a job's spec is read: cron, interval or once (remind/heartbeat reuse them)."""
    if kind in ("cron", "interval", "once"):
        return kind
    if kind == "heartbeat":
        return "interval"
    if kind == "remind":
        return "once" if RELATIVE.match(spec) or _looks_iso(spec) else "cron"
    raise ScheduleError(f"unknown job kind {kind!r}")


def _looks_iso(text: str) -> bool:
    try:
        datetime.fromisoformat(str(text).strip())
        return True
    except ValueError:
        return False


def first_run(kind: str, spec: str, tz: str, now: float) -> float:
    how = spec_kind(kind, spec)
    if how == "cron":
        validate_cron(spec)
        return next_cron(spec, tz, now)
    if how == "interval":
        return now + duration(spec)
    when = instant(spec, tz, now)
    if when < now - 60:
        raise ScheduleError("that time is in the past")
    return when


def next_run(kind: str, spec: str, tz: str, scheduled_for: float, now: float) -> float | None:
    """The run after ``scheduled_for`` that is not in the past; None for one-shot jobs."""
    how = spec_kind(kind, spec)
    if how == "once":
        return None
    if how == "interval":
        step = duration(spec)
        nxt = scheduled_for + step
        if nxt <= now:  # skip the missed slots
            nxt += step * (int((now - nxt) // step) + 1)
        return nxt
    return next_cron(spec, tz, max(scheduled_for, now))


def min_interval(kind: str, spec: str, tz: str, now: float) -> float:
    """The shortest gap between two runs (one-shot jobs: infinity)."""
    how = spec_kind(kind, spec)
    if how == "once":
        return float("inf")
    if how == "interval":
        return duration(spec)
    first = next_cron(spec, tz, now)
    gaps, current = [], first
    for _ in range(8):
        nxt = next_cron(spec, tz, current)
        gaps.append(nxt - current)
        current = nxt
    return min(gaps)


def describe(ts: float | None, tz: str) -> str:
    if ts is None:
        return "-"
    return datetime.fromtimestamp(ts, zone(tz)).strftime("%Y-%m-%d %H:%M %Z")


def utc_now() -> float:
    return datetime.now(UTC).timestamp()


def as_timedelta(seconds: float) -> timedelta:
    return timedelta(seconds=seconds)
