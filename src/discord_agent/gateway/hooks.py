"""Post-tool hooks: turn finished tool calls into attachments of the answer.

The built-in ``files`` hook implements a convention any tool can use: a JSON result
with ``{"files": [{"path": "...", "name": "chart.png"}]}`` gets those files attached,
as long as each path is inside the session's scratch directory or the instance
``outbox/`` (so a tool result cannot make the bot upload arbitrary files).

Packs can add hooks through the ``discord_agent.hooks`` entry point group: a callable
``hook(call: ToolCall, ctx: HookContext) -> list[tuple[str, bytes]]`` (file name and
content), sync or async.
"""

from __future__ import annotations

import inspect
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any

from discord_agent.agent.events import ToolCall

log = logging.getLogger(__name__)
ENTRY_POINTS = "discord_agent.hooks"
MAX_FILES = 10
MAX_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class HookContext:
    session_id: str
    tier: str
    allowed_roots: tuple[Path, ...]


def _inside(path: Path, roots: tuple[Path, ...]) -> bool:
    try:
        real = path.resolve(strict=True)
    except OSError:
        return False
    return any(real.is_relative_to(root.resolve()) for root in roots if root.exists())


def files_hook(call: ToolCall, ctx: HookContext) -> list[tuple[str, bytes]]:
    try:
        data = json.loads(call.result_text)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(data, dict) or not isinstance(data.get("files"), list):
        return []
    out = []
    for item in data["files"][:MAX_FILES]:
        if not isinstance(item, dict) or not item.get("path"):
            continue
        path = Path(str(item["path"]))
        if not _inside(path, ctx.allowed_roots):
            log.warning("hook: %s is outside the allowed roots; not attached", path)
            continue
        if path.stat().st_size > MAX_BYTES:
            continue
        out.append((str(item.get("name") or path.name)[:100], path.read_bytes()))
    return out


BUILTIN: dict[str, Callable[..., Any]] = {"core.files": files_hook}


def load(names: list[str] | None = None) -> list[Callable[..., Any]]:
    hooks: list[Callable[..., Any]] = []
    for name in names if names is not None else ["core.files", "ep:*"]:
        if name in BUILTIN:
            hooks.append(BUILTIN[name])
        elif name.startswith("ep:"):
            for entry in metadata.entry_points(group=ENTRY_POINTS):
                if name[3:] in ("*", entry.name):
                    hooks.append(entry.load())
    return hooks


async def run(hooks: list[Callable[..., Any]], calls: list[ToolCall],
              ctx: HookContext) -> list[tuple[str, bytes]]:
    files: list[tuple[str, bytes]] = []
    for call in calls:
        for hook in hooks:
            try:
                result = hook(call, ctx)
                if inspect.isawaitable(result):
                    result = await result
            except Exception:  # noqa: BLE001 - a broken hook must not lose the answer
                log.exception("post-tool hook failed on %s", call.name)
                continue
            files.extend(result or [])
    return files[:MAX_FILES]
