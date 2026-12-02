"""One long-lived Pi worker serving one session, with per-prompt sinks.

A chat thread keeps talking while the agent works: a message sent during a run is
queued in Pi as a follow-up (not a second worker on the same session file), and its
answer comes later in the same event stream. Each submitted prompt therefore gets a
``Sink``; a single pump task reads the worker's events and routes them to the sink
of the prompt being answered, in acceptance order:

- tool and progress events go to the oldest accepted prompt still unanswered;
- a final assistant message (stop reason ``stop`` or ``length``) answers that
  prompt and the next one becomes current;
- ``agent_settled`` ends every accepted prompt that got no answer (aborted, provider
  error, empty run); the worker exiting ends every prompt, accepted or not.

Every sink receives exactly one ``done`` event. Each assistant message's token usage
is reported to the current prompt as a ``usage`` event (for accounting and quotas).

What happens to a message sent while a run is active is chosen per call
(``when_busy``): ``follow_up`` waits until the run ends, ``steer`` is delivered to the
running agent before its next model call, ``interrupt`` aborts the run first.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque

from discord_agent.agent.backend import TurnReported
from discord_agent.agent.events import Sink, ToolCall, TurnEvent, Usage, WhenBusy
from discord_agent.backends.pi_rpc.worker import DIALOG_METHODS, PiError, PiWorker, _result_text

log = logging.getLogger(__name__)

FINAL_STOPS = frozenset({"stop", "length"})


__all__ = ["SessionWorker", "Sink", "TurnEvent", "assistant_text"]


def assistant_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content or [] if b.get("type") == "text").strip()


class SessionWorker:
    def __init__(self, session_id: str, spec: object, worker: PiWorker):
        self.id = session_id
        self.spec = spec
        self.worker = worker
        self.started_at = time.monotonic()
        self.last_used = self.started_at
        self._waiting: dict[str, Sink] = {}   # sent, response not yet seen
        self._active: deque[Sink] = deque()   # accepted, unanswered, oldest first
        self._calls: dict[str, ToolCall] = {}
        self._error: str | None = None
        self._pump_task: asyncio.Task | None = None
        self._side_tasks: set[asyncio.Task] = set()
        self._notices: deque[tuple[float, dict]] = deque(maxlen=50)
        self.dead = False

    @property
    def busy(self) -> bool:
        return bool(self._waiting or self._active)

    @property
    def age(self) -> float:
        return time.monotonic() - self.started_at

    @property
    def idle_for(self) -> float:
        return 0.0 if self.busy else time.monotonic() - self.last_used

    async def start(self) -> None:
        await self.worker.start()
        self._pump_task = asyncio.create_task(self._pump(), name=f"pump-{self.id}")

    async def submit(self, message: str, sink: Sink, images: list[dict] | None = None, *,
                     when_busy: WhenBusy = "follow_up") -> None:
        """Send a prompt; while a run is active it follows up, steers or interrupts."""
        if self.dead:
            raise PiError("worker has exited")
        self.last_used = time.monotonic()
        command: dict = {"type": "prompt", "message": message}
        if self.busy and when_busy == "interrupt":
            await self.abort()
        if self.busy:
            command["streamingBehavior"] = "steer" if when_busy == "steer" else "followUp"
        if images:
            command["images"] = images
        request_id = self.worker.next_id()
        self._waiting[request_id] = sink
        try:
            await self.worker.request(command, request_id=request_id)
        except Exception as error:
            if self._waiting.pop(request_id, None) is not None:
                await self._finish(sink, "error", str(error))
                raise TurnReported(str(error)) from error
            raise

    async def abort(self) -> None:
        """Drop queued follow-ups, then stop the run (Pi answers once idle)."""
        await self.clear_queue()
        await self.worker.request({"type": "abort"}, timeout=60)

    async def clear_queue(self) -> None:
        with contextlib.suppress(PiError, TimeoutError):
            await self.worker.request({"type": "clear_queue"}, timeout=10)

    async def compact(self) -> dict:
        """Summarize older context (only when idle; Pi refuses during a run)."""
        response = await self.worker.request({"type": "compact"}, timeout=600)
        return response.get("data") or {}

    async def stats(self) -> dict:
        """Token, cost and context-window figures of the whole session."""
        response = await self.worker.request({"type": "get_session_stats"}, timeout=30)
        return response.get("data") or {}

    async def close(self) -> None:
        await self.worker.close()
        if self._pump_task:
            with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(self._pump_task, 5)

    async def _finish(self, sink: Sink, outcome: str, text: str = "",
                      notices: list[dict] | None = None) -> None:
        try:
            await sink.on_event(TurnEvent("done", text=text, outcome=outcome, notices=notices or []))
        except Exception:  # a broken sink must not stop the pump
            log.exception("sink failed on done")

    async def _emit(self, event: TurnEvent) -> None:
        if not self._active:
            return
        try:
            await self._active[0].on_event(event)
        except Exception:
            log.exception("sink failed on %s", event.kind)

    async def _pump(self) -> None:
        try:
            async for event in self.worker.events():
                await self._handle(event)
                if event.get("type") == "_exit":
                    return
        finally:
            self.dead = True
            leftovers = [*self._active, *self._waiting.values()]
            self._active.clear()
            self._waiting.clear()
            for sink in leftovers:
                await self._finish(sink, "exited", self.worker.stderr_tail())

    async def _handle(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "_accepted":
            sink = self._waiting.pop(str(event.get("id")), None)
            if sink is None:
                return
            if event.get("disposition") == "handled":
                # An extension command ran instead of the agent; its notices can come
                # just before or after this marker, so collect them over a short window.
                since = time.monotonic() - 1.0
                task = asyncio.create_task(self._finish_handled(sink, since))
                self._side_tasks.add(task)
                task.add_done_callback(self._side_tasks.discard)
                return
            self._active.append(sink)
            queued = event.get("disposition") == "queued"
            with contextlib.suppress(Exception):
                await sink.on_event(TurnEvent("accepted", queued=queued))
        elif kind == "tool_execution_start":
            call = ToolCall(event["toolCallId"], event["toolName"], event.get("args") or {})
            self._calls[call.id] = call
            await self._emit(TurnEvent("tool_start", tool=call))
        elif kind == "tool_execution_end":
            call = self._calls.pop(event["toolCallId"], None) or ToolCall(
                event["toolCallId"], event["toolName"], event.get("args") or {})
            call.result_text = _result_text(event.get("result"))
            call.is_error = bool(event.get("isError"))
            call.duration_ms = event.get("durationMs")
            await self._emit(TurnEvent("tool_end", tool=call))
        elif kind == "message_end" and (event.get("message") or {}).get("role") == "assistant":
            message = event["message"]
            stop = message.get("stopReason")
            text = assistant_text(message)
            usage = Usage.from_pi(message.get("usage"), str(message.get("model") or ""))
            if usage is not None:
                await self._emit(TurnEvent("usage", usage=usage))
            if stop in FINAL_STOPS and self._active:
                sink = self._active.popleft()
                self._error = None
                try:
                    await sink.on_event(TurnEvent("answer", text=text, truncated=stop == "length"))
                except Exception:
                    log.exception("sink failed on answer")
                await self._finish(sink, "answered")
            elif stop == "error":
                self._error = message.get("errorMessage") or "model error"
            elif text and stop == "toolUse":
                await self._emit(TurnEvent("note", text=text))
        elif kind == "auto_retry_start":
            await self._emit(TurnEvent("retry", text=str(event.get("errorMessage") or "")))
        elif kind == "extension_ui_request":
            self._notices.append((time.monotonic(), event))
            if event.get("method") in DIALOG_METHODS:
                with contextlib.suppress(Exception):
                    await self.worker._cancel_dialog(event)
        elif kind == "agent_settled":
            outcome = "aborted" if event.get("aborted") else ("error" if self._error else "no_answer")
            error, self._error = self._error, None
            while self._active:
                await self._finish(self._active.popleft(), outcome, error or "")
            self.last_used = time.monotonic()

    async def _finish_handled(self, sink: Sink, since: float, wait: float = 0.8) -> None:
        await asyncio.sleep(wait)
        notices = [e for t, e in self._notices if t >= since]
        await self._finish(sink, "handled", notices=notices)
