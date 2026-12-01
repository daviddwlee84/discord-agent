"""Admin API resources: the source of truth for ``api/openapi.v1.json``.

Responses allow extra fields (clients must ignore unknown ones); requests forbid them.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class Resource(BaseModel):
    model_config = ConfigDict(extra="allow")


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Problem(Resource):
    """RFC 9457 problem details."""
    type: str = "about:blank"
    title: str
    status: int
    code: str
    detail: str = ""


class WorkerCounts(Resource):
    live: int
    busy: int
    max: int


class DiscordStatus(Resource):
    connected: bool
    latency_ms: float | None = None


class Status(Resource):
    name: str
    build: str
    uptime_s: int
    discord: DiscordStatus
    workers: WorkerCounts
    guilds: dict[str, int]
    jobs: dict[str, int]
    tiers: list[str]
    profiles: list[str]
    backend: str
    schema_: int = Field(alias="schema")


class Guild(Resource):
    id: str
    name: str | None = None
    status: str
    max_tier: str | None = None
    managed: str
    config_version: int
    overlay: dict[str, Any] = Field(default_factory=dict)
    joined_at: float | None = None
    registered_by: str | None = None
    warnings: list[str] = Field(default_factory=list)


class GuildEffective(Resource):
    id: str
    status: str
    config: dict[str, Any]
    warnings: list[str] = Field(default_factory=list)


class Channel(Resource):
    id: str
    name: str
    category: str | None = None
    everyone_can_read: bool
    tier: str | None = None
    mode: str


class Session(Resource):
    id: str
    tier: str
    profile: str
    surface: str
    guild_id: str | None = None
    channel_id: str | None = None
    thread_id: str | None = None
    created_by: str | None = None
    title: str | None = None
    created_at: float
    last_active: float
    status: str
    workspace: str | None = None
    forked_from: str | None = None
    worker: str | None = None


class Worker(Resource):
    session: str
    tier: str
    profile: str
    exec_mode: str
    model: str
    thinking: str
    busy: bool
    dead: bool
    age_s: int
    idle_s: int
    guild_id: str | None = None
    title: str | None = None


class Job(Resource):
    id: str
    name: str
    guild_id: str | None = None
    channel_id: str
    delivery: str
    kind: str
    spec: str
    tz: str
    prompt: str
    profile: str | None = None
    tier: str
    status: str
    next_run_at: float | None = None
    last_run_at: float | None = None
    misfire: str
    failures: int
    created_by: str
    created_via: str


class JobRun(Resource):
    id: str
    job_id: str
    scheduled_for: float
    started_at: float | None = None
    finished_at: float | None = None
    outcome: str | None = None
    session_id: str | None = None
    message_id: str | None = None
    error: str | None = None


class Draft(Resource):
    id: str
    status: str
    tier: str
    requester: str
    target_channel: str
    target_guild: str | None = None
    mode: str
    title: str
    body: str
    created_at: float


class Note(Resource):
    id: str
    tier: str
    scope: str
    guild: str | None = None
    channel: str | None = None
    kind: str
    text: str
    status: str
    via: str
    created_at: str


class UsageRow(Resource):
    key: str | None = None
    calls: int
    sessions: int
    input: int | None = None
    output: int | None = None
    cache_read: int | None = None
    cost: float | None = None


class AuditEntry(Resource):
    id: int
    ts: float
    actor: str
    action: str
    guild_id: str | None = None
    target: str | None = None
    detail: Any = None


class ModelRow(Resource):
    tier: str
    profile: str
    model: str | None = None
    thinking: str | None = None
    overridden: bool | None = None
    exec_discord: str | None = None
    error: str | None = None


class Models(Resource):
    models: list[ModelRow]
    overrides: list[dict[str, Any]]
    allowed: dict[str, list[str]]


class Plugins(Resource):
    layers: list[str]
    tools: list[dict[str, Any]]
    mcp_servers: list[str]
    extensions: list[str]
    workspaces: list[str]


class Event(Resource):
    seq: int
    topic: str
    type: str
    guild_id: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)


class Ok(Resource):
    pass


# -- requests ----------------------------------------------------------------------


class RegisterGuild(Request):
    max_tier: str | None = None


class JobCreate(Request):
    guild_id: str | None = None
    channel_id: str
    kind: str = "cron"
    spec: str
    prompt: str
    name: str | None = None
    tz: str | None = None
    profile: str | None = None
    delivery: str = "channel"
    session_mode: str = "fresh"
    misfire: str = "run_once"


class ModelOverride(Request):
    model: str
    thinking: str | None = None


class PolicyText(Request):
    text: str
