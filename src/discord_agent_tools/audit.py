"""Append-only audit log of tool calls: one JSON line per call, one file per day.

Arguments are kept (truncated) because they are what a reviewer needs to see
what was asked; results are not, only their size. Account ids in arguments are
masked like team-tier output.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from discord_agent_tools.redact import mask_ids

ARGS_LIMIT = 500


class Audit:
    def __init__(self, directory: Path | None):
        self.directory = directory
        self._lock = threading.Lock()

    def record(self, *, tool: str, tier: str | None, sid: str | None, args: dict[str, Any],
               outcome: str, started: float, size: int = 0, error: str | None = None) -> None:
        if self.directory is None:
            return
        now = datetime.now(UTC)
        entry = {
            "ts": now.isoformat(timespec="milliseconds"),
            "tool": tool,
            "tier": tier,
            "sid": sid,
            "args": mask_ids(json.dumps(args, ensure_ascii=False, default=str))[:ARGS_LIMIT],
            "outcome": outcome,
            "ms": round((time.monotonic() - started) * 1000),
            "bytes": size,
        }
        if error:
            entry["error"] = mask_ids(error)[:300]
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        path = self.directory / f"tools-{now:%Y%m%d}.jsonl"
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line)

    def keep_script(self, code: str) -> str:
        """Store a run_python script under runs/YYYYMMDD/<sha12>.py; return the sha."""
        digest = hashlib.sha256(code.encode()).hexdigest()
        if self.directory is None:
            return digest
        folder = self.directory / "runs" / f"{datetime.now(UTC):%Y%m%d}"
        target = folder / f"{digest[:12]}.py"
        with self._lock:
            folder.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(code)
        return digest
