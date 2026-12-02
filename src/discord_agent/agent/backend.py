"""The seam between the daemon and an agent runtime.

``AgentBackend`` owns live agent sessions (one per conversation) within a budget;
``AgentSession`` accepts prompts and reports progress through a ``Sink``. The Pi RPC
backend (``discord_agent.backends.pi_rpc``) is the only implementation today; the
interface is kept small so a durable backend can implement it later.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from discord_agent.agent.events import Sink, WhenBusy


@dataclass(frozen=True)
class SessionSpec:
    """What a session's worker is started with. A changed spec restarts the worker on
    the same session id once it is idle, so history carries over."""

    tier: str
    profile: str
    exec_mode: str
    model: str
    thinking: str
    workspace: str = "default"


@dataclass
class LaunchContext:
    """Backend-neutral launch inputs resolved by ``discord_agent.workspace``."""

    surface: str = "terminal"
    memory_note: str = ""
    token: str = ""
    fork_from: str | None = None  # session id to fork history from
    extra_env: dict[str, str] = field(default_factory=dict)


class BackendError(Exception):
    pass


class TurnReported(BackendError):
    """The turn failed and its sink already received the failure ("done", outcome error)."""


class AgentSession(Protocol):
    id: str
    spec: SessionSpec
    dead: bool

    @property
    def busy(self) -> bool: ...
    @property
    def age(self) -> float: ...
    @property
    def idle_for(self) -> float: ...

    async def submit(self, message: str, sink: Sink, images: list[dict] | None = None, *,
                     when_busy: WhenBusy = "follow_up") -> None: ...
    async def abort(self) -> None: ...
    async def clear_queue(self) -> None: ...
    async def compact(self) -> dict: ...
    async def stats(self) -> dict: ...
    async def close(self) -> None: ...


class AgentBackend(Protocol):
    name: str

    def get(self, session_id: str) -> AgentSession | None: ...
    async def acquire(self, session_id: str, spec: SessionSpec,
                      ctx: LaunchContext | None = None) -> AgentSession: ...
    async def release(self, session_id: str) -> bool: ...
    async def abort(self, session_id: str) -> bool: ...
    async def reap(self) -> list[str]: ...
    async def close_matching(self, predicate: Callable[[SessionSpec], bool]) -> list[str]: ...
    async def release_sessions(self, session_ids: set[str]) -> list[str]: ...
    def session_ids(self) -> list[str]: ...
    def snapshot(self) -> list[dict]: ...
    async def close_all(self) -> None: ...
