"""Session workers kept alive between messages, within a fixed budget.

One worker per active session (never two processes on one session file). A worker
is reused while its spec (tier, profile, exec mode, model) is unchanged; a changed
spec, such as a quick answer upgraded to a research thread, restarts it on the same
session id once it is idle, so the history carries over with the new flags. Idle
workers are closed after ``idle_ttl``; workers older than ``max_age`` are replaced
when idle, before their tool token expires.

While a worker is alive its session id is written to ``<run_dir>/<session>.pid``
so `discord-agent dev attach` can refuse to open a second process on the same session.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from pathlib import Path

from discord_agent.agent.backend import BackendError, LaunchContext, SessionSpec
from discord_agent.backends.pi_rpc.session import SessionWorker
from discord_agent.backends.pi_rpc.worker import PiWorker


class PoolError(BackendError):
    pass


WorkerSpec = SessionSpec  # the Pi backend's name for a session spec

# A factory may be async (the daemon fetches the place's memory before a worker starts).
WorkerFactory = Callable[[str, SessionSpec, LaunchContext | None], PiWorker | Awaitable[PiWorker]]


class PiRpcBackend:
    name = "pi-rpc"

    def __init__(self, factory: WorkerFactory, *, max_workers: int = 4, idle_ttl: float = 1200.0,
                 max_age: float = 5 * 3600.0, run_dir: Path | None = None):
        self.factory = factory
        self.max_workers = max_workers
        self.idle_ttl = idle_ttl
        self.max_age = max_age
        self.run_dir = run_dir
        self._sessions: dict[str, SessionWorker] = {}
        self._lock = asyncio.Lock()

    def get(self, session_id: str) -> SessionWorker | None:
        return self._sessions.get(session_id)

    async def acquire(self, session_id: str, spec: SessionSpec,
                      ctx: LaunchContext | None = None) -> SessionWorker:
        async with self._lock:
            current = self._sessions.get(session_id)
            if current is not None:
                stale = current.dead or (not current.busy and (
                    current.spec != spec or current.age > self.max_age))
                if stale:
                    await self._close(session_id)
                elif current.spec != spec:
                    raise PoolError("this session is still answering; try again when it is done")
                else:
                    return current
            await self._make_room()
            made = self.factory(session_id, spec, ctx)
            if inspect.isawaitable(made):
                made = await made
            worker = SessionWorker(session_id, spec, made)
            await worker.start()
            self._sessions[session_id] = worker
            self._write_pid(session_id, worker)
            return worker

    async def _make_room(self) -> None:
        while len(self._sessions) >= self.max_workers:
            idle = sorted((w for w in self._sessions.values() if not w.busy),
                          key=lambda w: w.last_used)
            if not idle:
                raise PoolError(f"all {self.max_workers} workers are busy; try again shortly")
            await self._close(idle[0].id)

    async def _close(self, session_id: str) -> None:
        worker = self._sessions.pop(session_id, None)
        if worker is not None:
            with contextlib.suppress(Exception):
                await worker.close()
        if self.run_dir is not None:
            with contextlib.suppress(FileNotFoundError):
                (self.run_dir / f"{session_id}.pid").unlink()

    def _write_pid(self, session_id: str, worker: SessionWorker) -> None:
        if self.run_dir is None or worker.worker.proc is None:
            return
        self.run_dir.mkdir(parents=True, exist_ok=True)
        (self.run_dir / f"{session_id}.pid").write_text(f"{worker.worker.proc.pid}\n")

    async def release(self, session_id: str) -> bool:
        """Close a session's worker if it is idle; False when busy or absent."""
        async with self._lock:
            worker = self._sessions.get(session_id)
            if worker is None or worker.busy:
                return False
            await self._close(session_id)
            return True

    async def abort(self, session_id: str) -> bool:
        worker = self._sessions.get(session_id)
        if worker is None or not worker.busy:
            return False
        await worker.abort()
        return True

    async def reap(self) -> list[str]:
        async with self._lock:
            gone = [w.id for w in self._sessions.values()
                    if w.dead or (not w.busy and w.idle_for > self.idle_ttl)]
            for session_id in gone:
                await self._close(session_id)
            return gone

    async def close_matching(self, predicate: Callable[[SessionSpec], bool]) -> list[str]:
        """Close idle workers whose spec matches (after a model change)."""
        async with self._lock:
            gone = [w.id for w in self._sessions.values()
                    if not w.busy and predicate(w.spec)]  # type: ignore[arg-type]
            for session_id in gone:
                await self._close(session_id)
            return gone

    async def release_sessions(self, session_ids: set[str]) -> list[str]:
        """Close the idle workers among ``session_ids`` (e.g. after the place's memory
        changed, so the next prompt starts with the new notes)."""
        async with self._lock:
            gone = [w.id for w in self._sessions.values() if w.id in session_ids and not w.busy]
            for session_id in gone:
                await self._close(session_id)
            return gone

    def session_ids(self) -> list[str]:
        return list(self._sessions)

    async def close_all(self) -> None:
        async with self._lock:
            for session_id in list(self._sessions):
                await self._close(session_id)

    def snapshot(self) -> list[dict]:
        return [{"session": w.id, **asdict(w.spec), "busy": w.busy, "dead": w.dead,
                 "age_s": round(w.age), "idle_s": round(w.idle_for)}  # type: ignore[call-overload]
                for w in self._sessions.values()]


def session_active_elsewhere(run_dir: Path, session_id: str) -> int | None:
    """The pid of a live daemon worker holding ``session_id``, if any."""
    pid_file = run_dir / f"{session_id}.pid"
    try:
        pid = int(pid_file.read_text().strip())
    except (FileNotFoundError, ValueError):
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        return pid
    return pid


WorkerPool = PiRpcBackend  # historical name
