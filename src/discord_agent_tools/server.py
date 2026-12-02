"""discord-agent tools service: FastMCP over streamable HTTP.

Every call must carry ``Authorization: Bearer <worker token>``; the token's tier,
exec mode and place (not anything the model says) decide which tools run and what
they return. Tools come from plugins (``discord_agent_tools.registry``); results are
compact JSON text kept under Pi's 20 KB truncation limit.
"""

from __future__ import annotations

import dataclasses
import functools
import inspect
import json
import logging
import os
import time
from collections.abc import Callable
from importlib import metadata
from pathlib import Path
from typing import Annotated, Any

import anyio
import tyro
import yaml
from mcp.server.fastmcp import Context, FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

from discord_agent_tools import auth, instance, registry
from discord_agent_tools.audit import Audit
from discord_agent_tools.redact import Redactor
from discord_agent_tools.registry import ToolDef

log = logging.getLogger("discord_agent.tools")

# Pi truncates text tool results above 20 KB in the middle; stay below that so the
# model sees whole results.
MAX_RESULT_CHARS = 16_000


def cap(text: str, limit: int = MAX_RESULT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 120] + f"\n...[truncated {len(text) - limit + 120} chars; narrow the query]"


def tool_tiers(tools: list[ToolDef], policy_file: str | Path | None = None) -> dict[str, set[str]]:
    """Which tiers may call each tool: the plugin's default, widened or narrowed by the
    tools policy file (``allow: {tool: [tiers]}``) except for exec tools."""
    known = auth.all_tiers()
    table = {t.name: set(t.tiers) if t.tiers is not None else set(known) for t in tools}
    path = policy_file or os.environ.get("DAGENT_TOOLS_POLICY")
    if path and Path(path).is_file():
        data = yaml.safe_load(Path(path).read_text()) or {}
        exec_tools = {t.name for t in tools if t.exec_mode}
        for name, allowed in (data.get("allow") or {}).items():
            if name in table and name not in exec_tools:
                table[name] = {t for t in allowed if t in known}
    return table


def daemon_tools(tools: list[ToolDef]) -> set[str]:
    return {t.name for t in tools if t.daemon_only}


class Gate:
    def __init__(self, key: bytes, tools: list[ToolDef], tiers_table: dict[str, set[str]]):
        self.key = key
        self.tools = {t.name: t for t in tools}
        self.tiers_table = tiers_table

    def check(self, header: str | None, name: str) -> auth.Claims:
        claims = auth.verify(self.key, auth.bearer(header))
        tool = self.tools[name]
        if claims.tier not in self.tiers_table.get(name, set()):
            raise auth.TokenError(f"{name} is not available to the {claims.tier} tier")
        if tool.daemon_only and claims.role != "daemon":
            raise auth.TokenError(f"{name} is reserved to the daemon")
        if tool.exec_mode and claims.exec != tool.exec_mode:
            raise auth.TokenError(f"{name} needs exec mode {tool.exec_mode}; "
                                  f"this session has {claims.exec}")
        return claims


def health(tools: list[ToolDef]) -> dict[str, Any]:
    """Unauthenticated liveness summary: versions and tool names only, no paths."""
    try:
        version = metadata.version("discord-agent")
    except metadata.PackageNotFoundError:
        version = "unknown"
    return {"ok": True, "version": version, "build": os.environ.get("DAGENT_BUILD", ""),
            "tools": sorted(t.name for t in tools)}


def _expose(mcp: FastMCP, tool: ToolDef, runner: Callable[..., Any]) -> None:
    """Register ``runner`` under the tool's name with the tool's own parameters plus the
    MCP context, so FastMCP derives the same input schema the plugin declared."""
    params = registry.call_signature(tool.fn)
    ctx_param = inspect.Parameter("ctx", inspect.Parameter.KEYWORD_ONLY, annotation=Context)
    ordered = ([p for p in params if p.default is inspect.Parameter.empty]
               + [p for p in params if p.default is not inspect.Parameter.empty])
    signature = inspect.Signature(
        [p.replace(kind=inspect.Parameter.KEYWORD_ONLY) for p in ordered] + [ctx_param],
        return_annotation=str)

    @functools.wraps(tool.fn)
    async def endpoint(**kwargs: Any) -> str:
        ctx = kwargs.pop("ctx")
        return await runner(ctx, **kwargs)

    endpoint.__signature__ = signature  # type: ignore[attr-defined]
    endpoint.__annotations__ = {p.name: p.annotation for p in signature.parameters.values()} | {
        "return": str}
    mcp.add_tool(endpoint, name=tool.name, description=tool.description,
                 annotations=tool.annotations)


def build(key: bytes, host: str = "127.0.0.1", port: int = 8765, audit_dir: Path | None = None,
          tools: list[ToolDef] | None = None, redactor: Redactor | None = None,
          instructions: str | None = None) -> FastMCP:
    tools = tools if tools is not None else registry.load()
    table = tool_tiers(tools)
    gate = Gate(key, tools, table)
    audit = Audit(audit_dir)
    redactor = redactor or Redactor.from_env()
    mcp = FastMCP(
        os.environ.get("DAGENT_MCP_ID", "agent"),
        instructions=instructions or (
            "Tools of this agent. Results are dated snapshots: say which source and date "
            "an answer rests on."),
        host=host, port=port, stateless_http=True, json_response=True,
    )

    def make_runner(tool: ToolDef) -> Callable[..., Any]:
        errors = (ValueError, *tool.errors)

        async def runner(context: Context, **kwargs: Any) -> str:
            started = time.monotonic()
            request = context.request_context.request
            header = request.headers.get("authorization") if request is not None else None
            try:
                claims = gate.check(header, tool.name)
            except auth.TokenError as error:
                log.warning("denied %s: %s", tool.name, error)
                audit.record(tool=tool.name, tier=None, sid=None, args=kwargs, outcome="denied",
                             started=started, error=str(error))
                return json.dumps({"error": f"denied: {error}"})
            log.info("call %s tier=%s sid=%s args=%s", tool.name, claims.tier, claims.sid,
                     json.dumps(kwargs, ensure_ascii=False, default=str)[:300])
            try:
                if inspect.iscoroutinefunction(tool.fn):
                    payload = await tool.fn(claims, **kwargs)
                else:
                    payload = await anyio.to_thread.run_sync(
                        lambda: tool.fn(claims, **kwargs), abandon_on_cancel=True)
            except errors as error:
                audit.record(tool=tool.name, tier=claims.tier, sid=claims.sid, args=kwargs,
                             outcome="error", started=started, error=str(error))
                return json.dumps({"error": str(error)}, ensure_ascii=False)
            text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
            text = cap(redactor.apply(claims.tier, text))
            audit.record(tool=tool.name, tier=claims.tier, sid=claims.sid, args=kwargs,
                         outcome="ok", started=started, size=len(text.encode()))
            return text

        return runner

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> JSONResponse:
        return JSONResponse(health(tools))

    for tool in tools:
        _expose(mcp, tool, make_runner(tool))
    return mcp


@dataclasses.dataclass(frozen=True)
class ToolsService:
    """The tools service: MCP over streamable HTTP for the agent's workers.

    Defaults come from the instance env file and the environment, read at start.
    """

    host: Annotated[str | None, tyro.conf.arg(metavar="HOST")] = None
    """Listen address (default: $DAGENT_TOOLS_HOST or 127.0.0.1)."""
    port: Annotated[int | None, tyro.conf.arg(metavar="PORT")] = None
    """Listen port (default: $DAGENT_TOOLS_PORT or 8765)."""
    audit_dir: Annotated[Path | None, tyro.conf.arg(metavar="DIR")] = None
    """Tool-call audit logs (default: $DAGENT_AUDIT_DIR or $DAGENT_HOME/audit)."""

    def run(self) -> int:
        host = self.host or os.environ.get("DAGENT_TOOLS_HOST", "127.0.0.1")
        port = self.port or int(os.environ.get("DAGENT_TOOLS_PORT", 8765))
        audit_dir = self.audit_dir or Path(os.environ.get("DAGENT_AUDIT_DIR")
                                           or instance.home() / "audit")
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
        # The agent config decides tiers, plugins and redaction; load it without the
        # Discord side (this process never imports discord.py).
        from discord_agent import settings

        config = settings.load()
        tools = registry.load(config.tools.plugins, config.tools.settings)
        server = build(auth.load_key(), host, port, audit_dir=audit_dir, tools=tools,
                       redactor=Redactor(config.redaction_rules()))
        server.run(transport="streamable-http")
        return 0


def main(argv: list[str] | None = None) -> int:
    instance.load_env()
    command = tyro.cli(ToolsService, args=argv, prog="discord-agent-tools")
    return command.run()


if __name__ == "__main__":
    raise SystemExit(main())
