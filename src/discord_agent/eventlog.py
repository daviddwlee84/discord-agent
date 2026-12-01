"""Append-only log of chat activity: one JSON line per event, one file per day.

It complements the tools service audit (``tools-*.jsonl``, MCP tool calls) with what
only the daemon sees: who asked what where, built-in tool calls (read, grep, bash),
answers posted, refusals and tripwire blocks. Free text is truncated and has long
numeric ids masked; Discord snowflakes in id fields are kept, they are not secrets.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from discord_agent_tools.redact import mask_ids

TEXT_FIELDS = {"text": 500, "args": 300, "error": 300, "reason": 300}


class EventLog:
    def __init__(self, directory: Path | None, prefix: str = "chat"):
        self.directory = directory
        self.prefix = prefix
        self._lock = threading.Lock()

    def record(self, kind: str, **fields: Any) -> dict:
        now = datetime.now(UTC)
        entry: dict[str, Any] = {"ts": now.isoformat(timespec="milliseconds"), "kind": kind}
        for key, value in fields.items():
            if value is None:
                continue
            if key in TEXT_FIELDS:
                if not isinstance(value, str):
                    value = json.dumps(value, ensure_ascii=False, default=str)
                value = mask_ids(value)[: TEXT_FIELDS[key]]
            entry[key] = value
        if self.directory is not None:
            line = json.dumps(entry, ensure_ascii=False, default=str) + "\n"
            path = self.directory / f"{self.prefix}-{now:%Y%m%d}.jsonl"
            with self._lock:
                self.directory.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(line)
        return entry
