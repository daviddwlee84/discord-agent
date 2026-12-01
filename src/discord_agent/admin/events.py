"""The event hub: notable daemon events, stored (for replay) and pushed to listeners.

Every event gets a sequence number from the store, so the admin API's event stream
(``GET /v1/events``, Server-Sent Events) can resume with ``Last-Event-ID``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any

from discord_agent.store import Store

log = logging.getLogger(__name__)
TOPICS = ("workers", "sessions", "jobs", "audit", "usage", "policy", "guilds", "drafts")


class EventHub:
    def __init__(self, store: Store):
        self.store = store
        self._listeners: set[asyncio.Queue] = set()

    def publish(self, topic: str, type_: str, data: dict[str, Any] | None = None,
                guild_id: str | None = None) -> int:
        data = data or {}
        try:
            seq = self.store.add_event(topic, type_, data, guild_id)
        except Exception:  # noqa: BLE001 - events must never break the caller
            log.exception("event store failed")
            return 0
        event = {"seq": seq, "topic": topic, "type": type_, "guild_id": guild_id, "data": data}
        for queue in list(self._listeners):
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(event)
        return seq

    async def subscribe(self, after: int = 0, topics: list[str] | None = None,
                        guild_ids: set[str] | None = None) -> AsyncIterator[dict]:
        """Stored events after ``after``, then live ones."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self._listeners.add(queue)
        try:
            last = after
            for event in self.store.events_after(after, topics):
                last = event["seq"]
                if guild_ids is None or event.get("guild_id") in guild_ids:
                    yield event
            while True:
                event = await queue.get()
                if event["seq"] <= last:
                    continue
                if topics and event["topic"] not in topics:
                    continue
                if guild_ids is not None and event.get("guild_id") not in guild_ids:
                    continue
                last = event["seq"]
                yield event
        finally:
            self._listeners.discard(queue)
