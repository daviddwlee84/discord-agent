"""The admin API: HTTP/JSON over a Unix socket (and optionally loopback TCP).

Every request needs ``Authorization: Bearer <secrets/admin_token>``; the token is the
instance owner's (actor ``local``), separate from the tool-signing key. Paths are
versioned (``/v1``); errors are RFC 9457 problem documents with a stable ``code``;
configuration writes take ``If-Match: <config_version>``; ``GET /v1/events`` streams
Server-Sent Events and resumes with ``Last-Event-ID``.

The route table below is also the source of ``api/openapi.v1.json``
(``scripts/gen_openapi.py``), which the Go client is generated from.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from discord_agent.admin import models as m
from discord_agent.admin.service import LOCAL, AdminError, AdminService
from discord_agent.config import Paths

log = logging.getLogger(__name__)
API_VERSION = "1.0.0"
PING_S = 15.0


@dataclass(frozen=True)
class Op:
    method: str
    path: str
    op_id: str
    summary: str
    handler: str
    response: type[BaseModel] | None = None
    many: bool = False
    body: type[BaseModel] | None = None
    query: dict[str, str] = field(default_factory=dict)   # name -> json type
    stream: bool = False


OPS: list[Op] = [
    Op("GET", "/v1/health", "getHealth", "Liveness", "health", m.Ok),
    Op("GET", "/v1/status", "getStatus", "Daemon status", "status", m.Status),
    Op("GET", "/v1/guilds", "listGuilds", "Servers the bot knows", "guilds", m.Guild, True,
       query={"status": "string"}),
    Op("GET", "/v1/guilds/{id}", "getGuild", "One server", "guild", m.Guild),
    Op("GET", "/v1/guilds/{id}/effective", "getGuildEffective", "Effective server config",
       "guild_effective", m.GuildEffective),
    Op("GET", "/v1/guilds/{id}/channels", "listGuildChannels", "Channels with tier and mode",
       "guild_channels", m.Channel, True),
    Op("POST", "/v1/guilds/{id}/register", "registerGuild", "Activate a server", "guild_register",
       m.Guild, body=m.RegisterGuild),
    Op("POST", "/v1/guilds/{id}/block", "blockGuild", "Silence a server", "guild_block", m.Guild),
    Op("POST", "/v1/guilds/{id}/unblock", "unblockGuild", "Unblock (back to pending)",
       "guild_unblock", m.Guild),
    Op("POST", "/v1/guilds/{id}/leave", "leaveGuild", "Leave a server", "guild_leave", m.Guild),
    Op("PATCH", "/v1/guilds/{id}/config", "patchGuildConfig",
       "Merge into the server's runtime config (If-Match: config_version)", "guild_patch", m.Guild,
       body=None),
    Op("GET", "/v1/policy", "getPolicy", "Owner policy (policy.yaml)", "policy", m.Ok),
    Op("POST", "/v1/policy/validate", "validatePolicy", "Validate policy YAML",
       "policy_validate", m.Ok, body=m.PolicyText),
    Op("POST", "/v1/policy/reload", "reloadPolicy", "Reload policy.yaml", "policy_reload", m.Ok),
    Op("GET", "/v1/sessions", "listSessions", "Sessions", "sessions", m.Session, True,
       query={"guild": "string", "active": "boolean", "limit": "integer"}),
    Op("GET", "/v1/sessions/{id}", "getSession", "One session", "session", m.Session),
    Op("POST", "/v1/sessions/{id}/abort", "abortSession", "Stop the current run",
       "session_abort", m.Ok),
    Op("POST", "/v1/sessions/{id}/release", "releaseSession", "Close an idle worker",
       "session_release", m.Ok),
    Op("GET", "/v1/workers", "listWorkers", "Live workers", "workers", m.Worker, True),
    Op("GET", "/v1/jobs", "listJobs", "Scheduled tasks", "jobs", m.Job, True,
       query={"guild": "string", "status": "string"}),
    Op("POST", "/v1/jobs", "createJob", "Schedule a task", "job_create", m.Job, body=m.JobCreate),
    Op("GET", "/v1/jobs/{id}", "getJob", "One scheduled task", "job", m.Job),
    Op("DELETE", "/v1/jobs/{id}", "deleteJob", "Delete a scheduled task", "job_delete", m.Ok),
    Op("POST", "/v1/jobs/{id}/pause", "pauseJob", "Pause", "job_pause", m.Job),
    Op("POST", "/v1/jobs/{id}/resume", "resumeJob", "Resume", "job_resume", m.Job),
    Op("POST", "/v1/jobs/{id}/run", "runJob", "Run now", "job_run", m.Ok),
    Op("GET", "/v1/jobs/{id}/runs", "listJobRuns", "Recent runs", "job_runs", m.JobRun, True,
       query={"limit": "integer"}),
    Op("GET", "/v1/drafts", "listDrafts", "Drafts", "drafts", m.Draft, True,
       query={"status": "string", "guild": "string"}),
    Op("POST", "/v1/drafts/{id}/reject", "rejectDraft", "Cancel a pending draft",
       "draft_reject", m.Draft),
    Op("GET", "/v1/memory", "listMemory", "Saved notes", "memory", m.Note, True,
       query={"guild": "string", "channel": "string", "q": "string", "limit": "integer"}),
    Op("DELETE", "/v1/memory/{id}", "deleteMemory", "Remove a note", "memory_delete", m.Ok,
       query={"guild": "string"}),
    Op("GET", "/v1/usage", "getUsage", "Token and cost totals", "usage", m.UsageRow, True,
       query={"since": "number", "until": "number", "guild": "string", "group_by": "string"}),
    Op("GET", "/v1/audit", "listAudit", "Administrative changes", "audit", m.AuditEntry, True,
       query={"since": "number", "guild": "string", "limit": "integer"}),
    Op("GET", "/v1/models", "getModels", "Models per tier and profile", "models", m.Models),
    Op("PUT", "/v1/models/{tier}/{profile}", "setModelOverride", "Override a model",
       "model_set", m.Models, body=m.ModelOverride),
    Op("DELETE", "/v1/models/{tier}/{profile}", "clearModelOverride", "Remove an override",
       "model_clear", m.Models),
    Op("GET", "/v1/plugins", "getPlugins", "Packs, tools, servers", "plugins", m.Plugins),
    Op("GET", "/v1/events", "streamEvents", "Event stream (SSE; Last-Event-ID resumes)",
       "events", m.Event, stream=True, query={"topics": "string", "after": "integer"}),
]


def problem(error: AdminError) -> JSONResponse:
    return JSONResponse({"type": "about:blank", "title": error.code.replace("_", " "),
                         "status": error.status, "code": error.code, "detail": str(error)},
                        status_code=error.status, media_type="application/problem+json")


def load_token(paths: Paths, create: bool = False) -> str:
    path = paths.secret("admin_token")
    explicit = os.environ.get("DAGENT_ADMIN_TOKEN")
    if explicit:
        return explicit
    if not path.is_file():
        if not create:
            raise FileNotFoundError(path)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(secrets.token_urlsafe(32) + "\n")
    return path.read_text().strip()


class Handlers:
    def __init__(self, service: AdminService):
        self.s = service

    async def health(self, r: Request) -> Any:
        return {"ok": True}

    async def status(self, r: Request) -> Any:
        return self.s.status()

    async def guilds(self, r: Request) -> Any:
        return self.s.guilds(LOCAL, r.query_params.get("status"))

    async def guild(self, r: Request) -> Any:
        return self.s.guild(LOCAL, r.path_params["id"])

    async def guild_effective(self, r: Request) -> Any:
        return self.s.guild_effective(LOCAL, r.path_params["id"])

    async def guild_channels(self, r: Request) -> Any:
        return await self.s.guild_channels(LOCAL, r.path_params["id"])

    async def guild_register(self, r: Request) -> Any:
        body = await _body(r, m.RegisterGuild)
        return self.s.guild_register(LOCAL, r.path_params["id"], body.max_tier)

    async def guild_block(self, r: Request) -> Any:
        return self.s.guild_set_status(LOCAL, r.path_params["id"], "blocked")

    async def guild_unblock(self, r: Request) -> Any:
        return self.s.guild_set_status(LOCAL, r.path_params["id"], "pending")

    async def guild_leave(self, r: Request) -> Any:
        return await self.s.guild_leave(LOCAL, r.path_params["id"])

    async def guild_patch(self, r: Request) -> Any:
        patch = await _json(r)
        if not isinstance(patch, dict):
            raise AdminError("invalid", "the body must be a JSON object")
        match = r.headers.get("if-match")
        version = int(match.strip('"')) if match and match.strip('"').isdigit() else None
        return self.s.guild_patch(LOCAL, r.path_params["id"], patch, version)

    async def policy(self, r: Request) -> Any:
        return self.s.policy_show(LOCAL)

    async def policy_validate(self, r: Request) -> Any:
        return self.s.policy_validate(LOCAL, (await _body(r, m.PolicyText)).text)

    async def policy_reload(self, r: Request) -> Any:
        return self.s.policy_reload(LOCAL)

    async def sessions(self, r: Request) -> Any:
        q = r.query_params
        return self.s.sessions(LOCAL, q.get("guild"), q.get("active") in ("1", "true"),
                               int(q.get("limit") or 100))

    async def session(self, r: Request) -> Any:
        return self.s.session(LOCAL, r.path_params["id"])

    async def session_abort(self, r: Request) -> Any:
        return await self.s.session_abort(LOCAL, r.path_params["id"])

    async def session_release(self, r: Request) -> Any:
        return await self.s.session_release(LOCAL, r.path_params["id"])

    async def workers(self, r: Request) -> Any:
        return self.s.workers(LOCAL)

    async def jobs(self, r: Request) -> Any:
        return self.s.jobs(LOCAL, r.query_params.get("guild"), r.query_params.get("status"))

    async def job_create(self, r: Request) -> Any:
        return self.s.job_create(LOCAL, (await _body(r, m.JobCreate)).model_dump())

    async def job(self, r: Request) -> Any:
        return self.s.job(LOCAL, r.path_params["id"])

    async def job_delete(self, r: Request) -> Any:
        return self.s.job_delete(LOCAL, r.path_params["id"])

    async def job_pause(self, r: Request) -> Any:
        return self.s.job_status(LOCAL, r.path_params["id"], "paused")

    async def job_resume(self, r: Request) -> Any:
        return self.s.job_status(LOCAL, r.path_params["id"], "active")

    async def job_run(self, r: Request) -> Any:
        return await self.s.job_run_now(LOCAL, r.path_params["id"])

    async def job_runs(self, r: Request) -> Any:
        return self.s.job_runs(LOCAL, r.path_params["id"], int(r.query_params.get("limit") or 50))

    async def drafts(self, r: Request) -> Any:
        return self.s.drafts(LOCAL, r.query_params.get("status"), r.query_params.get("guild"))

    async def draft_reject(self, r: Request) -> Any:
        return self.s.draft_reject(LOCAL, r.path_params["id"])

    async def memory(self, r: Request) -> Any:
        q = r.query_params
        return await self.s.memory(LOCAL, q.get("guild"), q.get("channel"), q.get("q"),
                                   int(q.get("limit") or 100))

    async def memory_delete(self, r: Request) -> Any:
        return await self.s.memory_delete(LOCAL, r.path_params["id"], r.query_params.get("guild"))

    async def usage(self, r: Request) -> Any:
        q = r.query_params
        since = float(q.get("since") or time.time() - 7 * 86400)
        until = float(q["until"]) if q.get("until") else None
        return self.s.usage(LOCAL, since=since, until=until, guild_id=q.get("guild"),
                            group_by=q.get("group_by") or "guild")

    async def audit(self, r: Request) -> Any:
        q = r.query_params
        return self.s.audit(LOCAL, since=float(q["since"]) if q.get("since") else None,
                            guild_id=q.get("guild"), limit=int(q.get("limit") or 100))

    async def models(self, r: Request) -> Any:
        return self.s.models(LOCAL)

    async def model_set(self, r: Request) -> Any:
        body = await _body(r, m.ModelOverride)
        return await self.s.model_override(LOCAL, r.path_params["tier"], r.path_params["profile"],
                                           body.model, body.thinking)

    async def model_clear(self, r: Request) -> Any:
        return await self.s.model_override(LOCAL, r.path_params["tier"], r.path_params["profile"],
                                           None)

    async def plugins(self, r: Request) -> Any:
        return self.s.plugins(LOCAL)

    async def events(self, r: Request) -> Response:
        last = r.headers.get("last-event-id") or r.query_params.get("after") or "0"
        topics = [t for t in (r.query_params.get("topics") or "").split(",") if t]
        hub = self.s.daemon.hub

        async def stream():
            yield ": connected\n\n"
            source = hub.subscribe(int(last) if last.isdigit() else 0, topics or None).__aiter__()
            pending: asyncio.Task | None = None
            try:
                while True:
                    pending = pending or asyncio.ensure_future(source.__anext__())
                    done, _ = await asyncio.wait({pending}, timeout=PING_S)
                    if not done:
                        yield ": ping\n\n"
                        continue
                    event = pending.result()
                    pending = None
                    yield (f"id: {event['seq']}\nevent: {event['topic']}\n"
                           f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n")
            finally:
                if pending is not None:
                    pending.cancel()
                with contextlib.suppress(Exception):
                    await source.aclose()

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-API-Version": API_VERSION})


async def _json(r: Request) -> Any:
    raw = await r.body()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError as error:
        raise AdminError("invalid", f"bad JSON: {error}") from error


async def _body(r: Request, model: type[BaseModel]) -> Any:
    try:
        return model.model_validate(await _json(r))
    except ValidationError as error:
        raise AdminError("invalid", error.errors(include_url=False).__repr__()[:500]) from error


def build_app(service: AdminService, token: str) -> Starlette:
    handlers = Handlers(service)

    def wrap(op: Op) -> Callable[[Request], Awaitable[Response]]:
        handler = getattr(handlers, op.handler)

        async def endpoint(request: Request) -> Response:
            header = request.headers.get("authorization") or ""
            given = header[7:].strip() if header.lower().startswith("bearer ") else ""
            if not given or not hmac.compare_digest(given, token):
                return problem(AdminError("unauthorized", "missing or wrong admin token", 401))
            try:
                result = await handler(request)
            except AdminError as error:
                return problem(error)
            except Exception as error:  # noqa: BLE001 - reported, not crashing the API
                log.exception("admin API %s failed", op.op_id)
                return problem(AdminError("internal", str(error)[:300], 500))
            if isinstance(result, Response):
                return result
            return JSONResponse(json.loads(json.dumps(result, default=str)),
                                headers={"X-API-Version": API_VERSION})

        return endpoint

    routes = [Route(op.path, wrap(op), methods=[op.method]) for op in OPS]
    return Starlette(routes=routes)


async def serve(service: AdminService, paths: Paths) -> None:
    """Serve on ``run/admin.sock`` (0600, directory 0700) and ``DAGENT_ADMIN_ADDR`` if set."""
    import uvicorn

    token = load_token(paths, create=True)
    app = build_app(service, token)
    socket = paths.admin_socket
    socket.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(socket.parent, 0o700)
    with contextlib.suppress(FileNotFoundError):
        socket.unlink()
    servers = [uvicorn.Server(uvicorn.Config(app, uds=str(socket), log_level="warning"))]
    addr = os.environ.get("DAGENT_ADMIN_ADDR")
    if addr:
        host, _, port = addr.rpartition(":")
        servers.append(uvicorn.Server(uvicorn.Config(app, host=host or "127.0.0.1", port=int(port),
                                                     log_level="warning")))

    async def chmod_later() -> None:
        for _ in range(50):
            if socket.exists():
                os.chmod(socket, 0o600)
                return
            await asyncio.sleep(0.1)

    for server in servers:
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    log.info("admin API on %s%s", socket, f" and {addr}" if addr else "")
    await asyncio.gather(chmod_later(), *(s.serve() for s in servers))


def openapi() -> dict:
    """The OpenAPI 3.1 document of the routes above."""
    schemas: dict[str, Any] = {}

    def ref(model: type[BaseModel]) -> dict:
        schema = model.model_json_schema(ref_template="#/components/schemas/{model}",
                                         by_alias=True)
        for name, sub in (schema.pop("$defs", None) or {}).items():
            schemas[name] = sub
        schemas[model.__name__] = schema
        return {"$ref": f"#/components/schemas/{model.__name__}"}

    problem_ref = ref(m.Problem)
    paths: dict[str, dict] = {}
    for op in OPS:
        params = [{"name": name, "in": "path", "required": True, "schema": {"type": "string"}}
                  for name in _path_params(op.path)]
        params += [{"name": name, "in": "query", "required": False, "schema": {"type": kind}}
                   for name, kind in op.query.items()]
        if op.op_id == "patchGuildConfig":
            params.append({"name": "If-Match", "in": "header", "required": False,
                           "schema": {"type": "string"}})
        item = ref(op.response) if op.response else {"type": "object"}
        schema = {"type": "array", "items": item} if op.many else item
        responses: dict[str, Any] = {
            "200": {"description": "OK", "content": {
                ("text/event-stream" if op.stream else "application/json"): {"schema": schema}}},
            "default": {"description": "Problem", "content": {
                "application/problem+json": {"schema": problem_ref}}},
        }
        entry: dict[str, Any] = {"operationId": op.op_id, "summary": op.summary,
                                 "parameters": params, "responses": responses}
        if op.body is not None:
            entry["requestBody"] = {"required": True, "content": {
                "application/json": {"schema": ref(op.body)}}}
        elif op.op_id == "patchGuildConfig":
            entry["requestBody"] = {"required": True, "content": {
                "application/json": {"schema": {"type": "object", "additionalProperties": True}}}}
        paths.setdefault(op.path, {})[op.method.lower()] = entry
    return {"openapi": "3.1.0",
            "info": {"title": "discord-agent admin API", "version": API_VERSION},
            "servers": [{"url": "http://localhost"}],
            "security": [{"bearer": []}],
            "paths": paths,
            "components": {"schemas": dict(sorted(schemas.items())),
                           "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}}}


def _path_params(path: str) -> list[str]:
    import re

    return re.findall(r"\{(\w+)\}", path)


def write_openapi(target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(openapi(), indent=2, ensure_ascii=False) + "\n")
