"""Backend-neutral turn events.

Everything above the agent backend (daemon, gateway, scheduler, admin service) sees a
prompt's progress only through these types, so a backend other than ``pi --mode rpc``
(for example a Pi Durable harness) can be added without touching the surfaces.

Every submitted prompt gets one ``Sink``; the backend calls ``on_event`` in order and
always ends with exactly one ``done`` event.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Protocol

WhenBusy = Literal["follow_up", "steer", "interrupt"]
WHEN_BUSY: tuple[str, ...] = ("follow_up", "steer", "interrupt")

# done outcomes
OUTCOMES = ("answered", "handled", "aborted", "error", "no_answer", "exited")


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict
    result_text: str = ""
    is_error: bool = False
    duration_ms: float | None = None


@dataclass
class Usage:
    """Token and cost figures of one model call (Pi's ``Usage``)."""

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cost: float = 0.0
    model: str = ""

    @classmethod
    def from_pi(cls, usage: dict | None, model: str = "") -> Usage | None:
        if not usage:
            return None
        cost = usage.get("cost") or {}
        return cls(
            input=int(usage.get("input") or 0),
            output=int(usage.get("output") or 0),
            cache_read=int(usage.get("cacheRead") or 0),
            cache_write=int(usage.get("cacheWrite") or 0),
            cost=float(cost.get("total") or 0.0) if isinstance(cost, dict) else float(cost or 0.0),
            model=model,
        )


@dataclass
class TurnEvent:
    kind: str  # accepted | tool_start | tool_end | note | retry | usage | answer | done
    text: str = ""
    tool: ToolCall | None = None
    queued: bool = False      # accepted: waits behind a running prompt
    truncated: bool = False   # answer: the model hit its output limit
    outcome: str = ""         # done: one of OUTCOMES
    notices: list[dict] = field(default_factory=list)
    usage: Usage | None = None  # usage: one model call's figures


class Sink(Protocol):
    async def on_event(self, event: TurnEvent) -> None: ...
