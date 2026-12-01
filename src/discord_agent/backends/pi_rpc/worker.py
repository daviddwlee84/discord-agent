"""Asyncio client for ``pi --mode rpc``.

Framing: one JSON object per line, split on LF bytes only. Unicode line separators
(U+2028/U+2029) may appear inside JSON strings and must not split records, so the
reader works on raw bytes with its own buffer instead of ``readline``/``StreamReader``
line limits (tool results can be very large lines).
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path

from discord_agent.agent.events import ToolCall


class PiError(Exception):
    pass


# Extension dialogs block until the client answers. Nobody answers on these clients
# (the gate refuses instead of asking outside the terminal UI), so they are cancelled
# at once rather than left to hang the turn.
DIALOG_METHODS = frozenset({"select", "confirm", "input", "editor"})
ACCEPT_COMMANDS = frozenset({"prompt", "follow_up", "steer"})


@dataclass
class TurnResult:
    text: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    notices: list[dict] = field(default_factory=list)
    error: str | None = None


def split_records(buffer: bytearray) -> list[bytes]:
    """Pop complete LF-terminated records from ``buffer``; keep the partial tail."""
    records = []
    while True:
        index = buffer.find(b"\n")
        if index < 0:
            return records
        line = bytes(buffer[:index]).rstrip(b"\r")
        del buffer[: index + 1]
        if line:
            records.append(line)


def _result_text(result: dict | None) -> str:
    if not result:
        return ""
    parts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
    return "\n".join(parts)


class PiWorker:
    def __init__(self, argv: list[str], cwd: Path, env: dict[str, str]):
        self.argv = argv
        self.cwd = cwd
        self.env = env
        self.proc: asyncio.subprocess.Process | None = None
        self._ids = itertools.count(1)
        self._pending: dict[str, asyncio.Future] = {}
        self._events: asyncio.Queue[dict] = asyncio.Queue()
        self._stderr: deque[str] = deque(maxlen=200)
        self._tasks: list[asyncio.Task] = []

    async def start(self) -> None:
        self.proc = await asyncio.create_subprocess_exec(
            *self.argv, cwd=str(self.cwd), env=self.env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._tasks = [asyncio.create_task(self._read_stdout()),
                       asyncio.create_task(self._read_stderr())]

    async def _read_stdout(self) -> None:
        assert self.proc and self.proc.stdout
        buffer = bytearray()
        while chunk := await self.proc.stdout.read(1 << 16):
            buffer.extend(chunk)
            for line in split_records(buffer):
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    self._stderr.append(f"[non-json stdout] {line[:200]!r}")
                    continue
                request_id = record.get("id")
                if record.get("type") == "response" and request_id in self._pending:
                    self._pending.pop(request_id).set_result(record)
                    if record.get("command") in ACCEPT_COMMANDS and record.get("success"):
                        # Mark where in the event stream the prompt was accepted, so a
                        # consumer can tell events of an earlier run from this one's.
                        await self._events.put({
                            "type": "_accepted", "id": request_id,
                            "disposition": (record.get("data") or {}).get("disposition")})
                else:
                    await self._events.put(record)
        for future in self._pending.values():
            if not future.done():
                future.set_exception(PiError(f"pi exited: {self.stderr_tail()}"))
        await self._events.put({"type": "_exit"})

    async def _read_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        while line := await self.proc.stderr.readline():
            self._stderr.append(line.decode(errors="replace").rstrip())

    def stderr_tail(self, lines: int = 8) -> str:
        return " | ".join(list(self._stderr)[-lines:])

    async def _write(self, record: dict) -> None:
        if not self.proc or not self.proc.stdin:
            raise PiError("worker not started")
        self.proc.stdin.write((json.dumps(record, ensure_ascii=False) + "\n").encode())
        await self.proc.stdin.drain()

    async def _cancel_dialog(self, event: dict) -> None:
        await self._write({"type": "extension_ui_response", "id": event.get("id"), "cancelled": True})

    def next_id(self) -> str:
        return f"req-{next(self._ids)}"

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def request(self, command: dict, timeout: float = 60.0,
                      request_id: str | None = None) -> dict:
        request_id = request_id or self.next_id()
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        await self._write({**command, "id": request_id})
        response = await asyncio.wait_for(future, timeout)
        if not response.get("success", False):
            raise PiError(f"{command.get('type')} failed: {response.get('error')}")
        return response

    async def events(self) -> AsyncIterator[dict]:
        while True:
            event = await self._events.get()
            yield event
            if event.get("type") == "_exit":
                return

    async def prompt_and_wait(self, message: str, images: list[dict] | None = None,
                              timeout: float = 900.0) -> TurnResult:
        command: dict = {"type": "prompt", "message": message}
        if images:
            command["images"] = images
        response = await self.request(command)
        result = TurnResult(text=None)
        if (response.get("data") or {}).get("disposition") == "handled":
            return await self._drain_notices(result)
        calls: dict[str, ToolCall] = {}

        async def consume() -> None:
            async for event in self.events():
                kind = event.get("type")
                if kind == "tool_execution_start":
                    calls[event["toolCallId"]] = ToolCall(event["toolCallId"], event["toolName"],
                                                          event.get("args") or {})
                elif kind == "tool_execution_end":
                    call = calls.setdefault(event["toolCallId"], ToolCall(
                        event["toolCallId"], event["toolName"], event.get("args") or {}))
                    call.result_text = _result_text(event.get("result"))
                    call.is_error = bool(event.get("isError"))
                    call.duration_ms = event.get("durationMs")
                elif kind == "extension_ui_request" and event.get("method") == "notify":
                    result.notices.append(event)
                elif kind == "extension_ui_request" and event.get("method") in DIALOG_METHODS:
                    result.notices.append(event)
                    await self._cancel_dialog(event)
                elif kind == "agent_settled":
                    return
                elif kind == "_exit":
                    result.error = f"pi exited: {self.stderr_tail()}"
                    return

        try:
            await asyncio.wait_for(consume(), timeout)
        except TimeoutError:
            result.error = f"timed out after {timeout:.0f}s"
            with contextlib.suppress(Exception):
                await self.request({"type": "abort"}, timeout=10)
        result.tool_calls = list(calls.values())
        if result.error is None:
            text = await self.request({"type": "get_last_assistant_text"})
            result.text = (text.get("data") or {}).get("text")
        return result

    async def _drain_notices(self, result: TurnResult, first_wait: float = 20.0,
                             idle: float = 1.0) -> TurnResult:
        """Collect UI notices from a command an extension handled (no agent run)."""
        wait = first_wait
        with contextlib.suppress(TimeoutError):
            while True:
                event = await asyncio.wait_for(self._events.get(), wait)
                if event.get("type") == "extension_ui_request":
                    result.notices.append(event)
                    if event.get("method") in DIALOG_METHODS:
                        await self._cancel_dialog(event)
                    wait = idle
        return result

    async def close(self) -> None:
        if not self.proc:
            return
        if self.proc.stdin and not self.proc.stdin.is_closing():
            self.proc.stdin.close()
        try:
            await asyncio.wait_for(self.proc.wait(), 10)
        except TimeoutError:
            self.proc.terminate()
            await self.proc.wait()
        for task in self._tasks:
            task.cancel()


def worker_env_snapshot(env: dict[str, str]) -> dict[str, str]:
    """Environment keys safe to log (no tokens)."""
    return {k: v for k, v in env.items()
            if k.startswith(("DAGENT_", "PI_")) and "TOKEN" not in k and "KEY" not in k} | {
        "PATH": os.environ.get("PATH", "")[:80]}
