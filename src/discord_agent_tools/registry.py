"""Tool plugins for the tools service.

A plugin is a module (or object) with ``register(api: PluginAPI)`` that declares
tools with ``@api.tool(...)``. Each tool says which tiers may call it, whether it
needs an exec mode (``run_python``) and whether only the daemon may call it; the
service wraps every tool with the same token check, result cap, redaction and audit
log, so a plugin cannot skip them.

Plugins are selected by ``agent.yaml`` ``tools.plugins``:

- ``core.memory``, ``core.clock``, ``core.run_python``: built in;
- ``ep:<name>`` / ``ep:*``: entry points in the ``discord_agent.tools`` group;
- ``package.module`` or ``package.module:attr``: an importable plugin.

A tool function takes the caller's ``Claims`` first, then its own typed keyword
arguments, and returns JSON-serializable data. It may be sync (run in a thread) or
async.
"""

from __future__ import annotations

import importlib
import inspect
import typing
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import metadata
from typing import Any

from mcp.types import ToolAnnotations

ENTRY_POINT_GROUP = "discord_agent.tools"
BUILTIN = {
    "core.memory": "discord_agent_tools.plugins.memory",
    "core.clock": "discord_agent_tools.plugins.clock",
    "core.run_python": "discord_agent_tools.plugins.run_python",
}
DEFAULT_PLUGINS = ("core.memory", "core.clock", "core.run_python", "ep:*")

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
WRITES = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False,
                         idempotentHint=False)


class PluginError(Exception):
    pass


class ToolFailure(ValueError):
    """Raise from a tool to return ``{"error": message}`` to the model."""


@dataclass
class ToolDef:
    name: str
    fn: Callable[..., Any]
    tiers: frozenset[str] | None   # None: every tier
    description: str
    exec_mode: str | None = None   # needs this exec mode in the token; tiers cannot widen
    daemon_only: bool = False      # refused to workers, hidden from their tool lists
    annotations: ToolAnnotations = field(default_factory=lambda: READ_ONLY)
    plugin: str = ""
    errors: tuple[type[BaseException], ...] = ()

    def allowed(self, tier: str) -> bool:
        return self.tiers is None or tier in self.tiers


class PluginAPI:
    """What ``register`` receives."""

    def __init__(self, plugin: str, settings: dict[str, Any] | None = None):
        self.plugin = plugin
        self.settings = settings or {}
        self.tools: list[ToolDef] = []

    def tool(self, name: str | None = None, *, tiers: list[str] | None = None,
             exec_mode: str | None = None, daemon_only: bool = False,
             annotations: ToolAnnotations | None = None, description: str | None = None,
             errors: tuple[type[BaseException], ...] = ()) -> Callable:
        def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
            self.tools.append(ToolDef(
                name=name or fn.__name__, fn=fn,
                tiers=frozenset(tiers) if tiers is not None else None,
                description=description or inspect.getdoc(fn) or "",
                exec_mode=exec_mode, daemon_only=daemon_only,
                annotations=annotations or READ_ONLY, plugin=self.plugin, errors=errors))
            return fn
        return decorate


def _resolve(spec: str) -> list[tuple[str, Any]]:
    if spec in BUILTIN:
        return [(spec, importlib.import_module(BUILTIN[spec]))]
    if spec.startswith("ep:"):
        wanted = spec[3:]
        found = []
        for entry in metadata.entry_points(group=ENTRY_POINT_GROUP):
            if wanted in ("*", entry.name):
                found.append((f"ep:{entry.name}", entry.load()))
        if wanted != "*" and not found:
            raise PluginError(f"no tool plugin entry point named {wanted!r}")
        return found
    module_name, _, attr = spec.partition(":")
    try:
        module = importlib.import_module(module_name)
    except ImportError as error:
        raise PluginError(f"cannot import tool plugin {spec!r}: {error}") from error
    return [(spec, getattr(module, attr) if attr else module)]


def load(specs: list[str] | tuple[str, ...] | None = None,
         settings: dict[str, dict] | None = None) -> list[ToolDef]:
    """Load plugins and return their tools; duplicate tool names are an error."""
    tools: dict[str, ToolDef] = {}
    for spec in specs if specs is not None else DEFAULT_PLUGINS:
        for name, plugin in _resolve(spec):
            register = getattr(plugin, "register", None)
            if register is None:
                raise PluginError(f"tool plugin {name!r} has no register(api)")
            api = PluginAPI(name, (settings or {}).get(name.removeprefix("ep:")) or {})
            register(api)
            for tool in api.tools:
                if tool.name in tools:
                    raise PluginError(f"tool {tool.name!r} is defined by both "
                                      f"{tools[tool.name].plugin} and {name}")
                tools[tool.name] = tool
    return list(tools.values())


def call_signature(fn: Callable[..., Any]) -> list[inspect.Parameter]:
    """The tool's own parameters (everything after ``claims``), with resolved types."""
    hints = typing.get_type_hints(fn)
    params = list(inspect.signature(fn).parameters.values())[1:]
    return [p.replace(annotation=hints.get(p.name, p.annotation)) for p in params]
