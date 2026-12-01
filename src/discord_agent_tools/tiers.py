"""The ordered list of audience tiers, shared by the daemon and the tools service.

Tiers are configuration (``agent.yaml`` ``tiers:``), lowest privilege first; the
default is ``public < team < private``. Both processes must agree on the list, so the
daemon exports it to workers and the tools service as ``DAGENT_TIERS``.
"""

from __future__ import annotations

import os

DEFAULT_TIERS: tuple[str, ...] = ("public", "team", "private")
_configured: tuple[str, ...] | None = None


def configure(names: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    """Set the tier order for this process (and its children through the env)."""
    global _configured
    cleaned = tuple(str(n).strip() for n in names if str(n).strip())
    if not cleaned:
        raise ValueError("at least one tier is required")
    if len(set(cleaned)) != len(cleaned):
        raise ValueError(f"duplicate tier names: {cleaned}")
    _configured = cleaned
    os.environ["DAGENT_TIERS"] = ",".join(cleaned)
    return cleaned


def names() -> tuple[str, ...]:
    if _configured is not None:
        return _configured
    env = os.environ.get("DAGENT_TIERS")
    if env:
        return tuple(t.strip() for t in env.split(",") if t.strip())
    return DEFAULT_TIERS


def rank(tier: str) -> int:
    try:
        return names().index(tier)
    except ValueError as error:
        raise ValueError(f"unknown tier: {tier!r} (configured: {', '.join(names())})") from error


def top() -> str:
    return names()[-1]


def visible(tier: str) -> list[str]:
    """Tiers whose content a ``tier`` session may see (itself and below)."""
    limit = rank(tier)
    return [t for t in names() if rank(t) <= limit]
