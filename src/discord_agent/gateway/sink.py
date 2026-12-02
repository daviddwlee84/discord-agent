"""One prompt's life in a Discord channel: typing, a status message, then the answer.

The sink shows Discord's typing indicator while the agent works. A status message
(tool progress and a Stop button) appears only when the turn runs a tool, waits in a
queue, retries, or takes longer than a few seconds; it is edited at most every few
seconds (Discord rate-limits edits) and finally becomes the first chunk of the
answer. A quick answer without tools is simply posted as a reply. Every message the
sink posts is linked to the session, so a reply continues it.

Before anything is posted where the audience is below the most private tier, the text
is checked against the private-string denylist. A hit blocks the message (it is not
silently edited), tells the channel it was withheld, and alerts the owners.

Tools can hand files to the chat: post-tool hooks (``discord_agent.gateway.hooks``)
turn finished tool calls into attachments of the answer.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any, Protocol

from discord_agent import providers
from discord_agent.agent.backend import SessionSpec
from discord_agent.agent.events import ToolCall, TurnEvent
from discord_agent.gateway import render
from discord_agent.i18n import t
from discord_agent.store import SessionRow

log = logging.getLogger(__name__)

EDIT_INTERVAL = 2.5
STATUS_AFTER_S = 5.0  # show the status message after this long even without tools
DISCORD_MAX = 2000

OUTCOME_KEYS = {"aborted", "error", "no_answer", "exited"}


class SinkUI(Protocol):
    """What the sink needs from the bot, kept abstract for tests."""

    def stop_view(self, session_id: str) -> Any: ...
    def thread_view(self, session_id: str) -> Any: ...
    def file(self, name: str, text: str) -> Any: ...
    async def hook_files(self, calls: list[ToolCall], session: SessionRow) -> list[Any]: ...
    async def offer_feedback(self, message: Any) -> None: ...
    def link(self, message_id: int, session_id: str) -> None: ...
    def denylist_hits(self, text: str) -> list[str]: ...
    async def alert_admins(self, text: str) -> None: ...
    def record(self, kind: str, **fields: Any) -> None: ...


class DiscordSink:
    def __init__(self, ui: SinkUI, *, channel: Any, session: SessionRow, spec: SessionSpec,
                 audience: str, reply_to: Any = None, offer_thread: bool = False,
                 where: str = "", locale: str | None = None, trusted: bool = False,
                 header: str = "", on_usage: Any = None):
        self.ui = ui
        self.channel = channel
        self.reply_to = reply_to
        self.session = session
        self.spec = spec
        self.audience = audience
        self.offer_thread = offer_thread
        self.where = where
        self.locale = locale
        # trusted: the audience is the most private tier (no tripwire, interim notes shown)
        self.trusted = trusted
        self.header = header
        self.on_usage = on_usage
        self.message_ids: list[int] = []
        self.started = time.monotonic()
        self.status: Any = None
        self.tools: dict[str, list[str]] = {}
        self.tool_count = 0
        self.saved_notes = 0
        self.calls: list[ToolCall] = []
        self.queued = False
        self.note = ""
        self.retry = ""
        self.answer: str | None = None
        self.truncated = False
        self.finished = asyncio.Event()
        self._dirty = False
        self._last_edit = self.started
        self._ticker: asyncio.Task | None = None
        self._typing: asyncio.Task | None = None

    # -- posting ----------------------------------------------------------------

    async def _send(self, content: str, *, view: Any = None, files: list[Any] | None = None,
                    reply: bool = False) -> Any:
        kwargs: dict[str, Any] = {"content": content}
        if view is not None:
            kwargs["view"] = view
        if files:
            kwargs["files"] = files
        if reply and self.reply_to is not None:
            kwargs["reference"] = self.reply_to
            kwargs["mention_author"] = False
        message = await self.channel.send(**kwargs)
        self.ui.link(message.id, self.session.id)
        self.message_ids.append(message.id)
        return message

    async def begin(self) -> None:
        if hasattr(self.channel, "typing"):
            self._typing = asyncio.create_task(self._keep_typing())
        self._ticker = asyncio.create_task(self._tick())

    async def _keep_typing(self) -> None:
        with contextlib.suppress(Exception):
            async with self.channel.typing():  # re-sent every few seconds until done
                await self.finished.wait()

    async def _ensure_status(self) -> None:
        if self.status is None and not self.finished.is_set():
            self.status = await self._send(self._progress_text(),
                                           view=self.ui.stop_view(self.session.id), reply=True)
            self._last_edit = time.monotonic()

    def _progress_text(self) -> str:
        tools = [(name, state) for name, state in self.tools.values()]
        text = render.progress(time.monotonic() - self.started, tools, queued=self.queued,
                               note=self.note, retry=self.retry, locale=self.locale)
        return f"{self.header}\n{text}" if self.header else text

    async def _tick(self) -> None:
        while not self.finished.is_set():
            await asyncio.sleep(EDIT_INTERVAL)
            if self.finished.is_set():
                return
            if self.status is None:
                if self._dirty or time.monotonic() - self.started >= STATUS_AFTER_S:
                    self._dirty = False
                    with contextlib.suppress(Exception):
                        await self._ensure_status()
                continue
            # Edit when something changed, and every ~10 s for the elapsed time.
            stale = time.monotonic() - self._last_edit >= 10 and not self.queued
            if self._dirty or stale:
                self._dirty = False
                self._last_edit = time.monotonic()
                with contextlib.suppress(Exception):
                    await self.status.edit(content=self._progress_text())

    # -- events -----------------------------------------------------------------

    async def on_event(self, event: TurnEvent) -> None:
        if event.kind == "accepted":
            self.queued = event.queued
            if self.queued:
                await self._ensure_status()
        elif event.kind == "tool_start" and event.tool is not None:
            self.queued = False
            self.tools[event.tool.id] = [event.tool.name, "running"]
            await self._ensure_status()
        elif event.kind == "tool_end" and event.tool is not None:
            self.tool_count += 1
            entry = self.tools.setdefault(event.tool.id, [event.tool.name, "running"])
            entry[1] = "error" if event.tool.is_error else "ok"
            ok = not event.tool.is_error and '"error"' not in event.tool.result_text[:40]
            if event.tool.name.endswith("__memory_add") and ok:
                self.saved_notes += 1
            if ok:
                self.calls.append(event.tool)
        elif event.kind == "usage":
            if self.on_usage is not None and event.usage is not None:
                with contextlib.suppress(Exception):
                    self.on_usage(event.usage)
            return
        elif event.kind == "note":
            if self.trusted:  # interim text is not tripwire-checked; keep it private
                self.note = event.text
        elif event.kind == "retry":
            self.retry = event.text
            await self._ensure_status()
        elif event.kind == "answer":
            self.answer = event.text
            self.truncated = event.truncated
        elif event.kind == "done":
            try:
                await self._finalize(event)
            finally:
                self.finished.set()
            return
        self._dirty = True

    def _footer(self) -> str:
        extra = [t("sink.truncated", self.locale)] if self.truncated else []
        if self.saved_notes:
            extra.append(t("sink.notes_saved", self.locale, count=self.saved_notes))
        return render.footer(tier=self.spec.tier, profile=self.spec.profile, model=self.spec.model,
                             tools=self.tool_count, seconds=time.monotonic() - self.started,
                             extra=" · ".join(extra))

    async def _finalize(self, event: TurnEvent) -> None:
        for task in (self._ticker, self._typing):
            if task:
                task.cancel()
        footer = self._footer()
        if event.outcome == "handled":
            text = "\n".join(str(n.get("message", "")) for n in event.notices) \
                or t("outcome.handled", self.locale)
            await self._replace_status(f"{text[:1800]}\n{footer}")
            return
        if event.outcome != "answered":
            key = f"outcome.{event.outcome}" if event.outcome in OUTCOME_KEYS else "sink.failed"
            text = t(key, self.locale, error=self._error_text(event.text))
            await self._replace_status(f"{text}\n{footer}")
            return
        await self._post_answer(self.answer or "", footer)

    async def _replace_status(self, content: str, view: Any = None,
                              files: list[Any] | None = None) -> Any:
        """Turn the status message into ``content`` (or post it); return that message."""
        kwargs: dict[str, Any] = {"content": content[:DISCORD_MAX], "view": view}
        if files:
            kwargs["attachments"] = files
        if self.status is None:  # a quick answer: no status message was needed
            return await self._send(content[:DISCORD_MAX], view=view, files=files, reply=True)
        try:
            await self.status.edit(**kwargs)
            return self.status
        except Exception:  # the status message may be gone; post the text instead
            log.warning("status edit failed; sending a new message", exc_info=True)
            return await self._send(content[:DISCORD_MAX], view=view, files=files)

    async def _post_answer(self, text: str, footer: str) -> None:
        if not self.trusted:
            hits = self.ui.denylist_hits(text)
            if hits:
                self.ui.record("tripwire", session=self.session.id, hits=hits, where=self.where)
                await self._replace_status(t("sink.blocked", self.locale))
                await self.ui.alert_admins(t("sink.tripwire_alert", None, session=self.session.id,
                                             where=self.where, count=len(hits)))
                return
        if self.header:
            text = f"{self.header}\n{text}"
        parts, too_long = render.prepare_answer(text)
        files = []
        if self.calls:
            with contextlib.suppress(Exception):
                files = list(await self.ui.hook_files(self.calls, self.session))
        if too_long:
            files.append(self.ui.file("answer.md", text))
            parts[-1] += "\n\n" + t("sink.attached", self.locale)
        last = len(parts) - 1
        if len(parts[last]) + len(footer) + 1 <= DISCORD_MAX:
            parts[last] += "\n" + footer
        else:
            parts.append(footer)
            last += 1
        view = self.ui.thread_view(self.session.id) if self.offer_thread else None
        final = await self._replace_status(parts[0], view=view if last == 0 else None,
                                           files=files if last == 0 else None)
        for index in range(1, last + 1):
            final = await self._send(parts[index], view=view if index == last else None,
                                     files=files if index == last else None)
        with contextlib.suppress(Exception):
            await self.ui.offer_feedback(final)
        self.ui.record("answer", session=self.session.id, chars=len(text), chunks=last + 1,
                       attached=too_long, seconds=round(time.monotonic() - self.started, 1))

    def _error_text(self, raw: str) -> str:
        """A turn error for Discord: a remedy when one is known, never host paths."""
        known = providers.explain(raw)
        if known is not None:
            key, values = known
            return t(key, self.locale, tier=self.spec.tier, **values)
        return providers.scrub(raw)[:300]

    async def fail(self, message: str) -> None:
        """The turn could not start (pool full, ceiling); report on the status message."""
        for task in (self._ticker, self._typing):
            if task:
                task.cancel()
        self.finished.set()
        await self._replace_status(t("sink.failed", self.locale, error=self._error_text(message)))
