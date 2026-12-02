"""The chat daemon core, independent of the chat platform.

It owns the agent configuration, the owner policy (hot-reloaded), the server registry,
model profiles, the SQLite store, the agent backend and the event log, and turns a
routed prompt into an agent turn whose events go to a ``Sink``. The Discord gateway
(``discord_agent.gateway``), the scheduler and the admin API are adapters on top.

A session's model and exec mode are resolved from where and by whom it was created
(not from whoever speaks next), checked against the ceilings of the surface, and a
worker above its ceiling refuses to start.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path

from discord_agent import execmode, guilds
from discord_agent.admin.events import EventHub
from discord_agent.agent.backend import LaunchContext, SessionSpec
from discord_agent.agent.events import Sink, TurnEvent, Usage, WhenBusy
from discord_agent.backends.pi_rpc import launch
from discord_agent.backends.pi_rpc.pool import PiRpcBackend, PoolError
from discord_agent.backends.pi_rpc.worker import PiWorker
from discord_agent.config import Paths, checkout_sha
from discord_agent.eventlog import EventLog
from discord_agent.guilds import GuildConfig
from discord_agent.memory_client import MemoryClientError
from discord_agent.memory_client import call as memory_call
from discord_agent.policy import Place, Policy, PolicyError
from discord_agent.profiles import ModelChoice, Profiles
from discord_agent.settings import AgentConfig
from discord_agent.store import SessionRow, Store
from discord_agent.workspace import Runtime
from discord_agent_tools import auth
from discord_agent_tools.memory import digest as memory_digest
from discord_agent_tools.memory import injectable as memory_injectable
from discord_agent_tools.redact import Denylist

log = logging.getLogger(__name__)

TOKEN_GRACE_S = 900  # tool tokens outlive the worker's maximum age by this much
DAY_S = 86400


def env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


class QuotaExceeded(Exception):
    def __init__(self, key: str, **values: object):
        super().__init__(key)
        self.key = key
        self.values = values


class GuildRegistry:
    """Servers the bot is in: onboarding status and their effective configuration."""

    def __init__(self, store: Store, policy: callable, events: EventHub | None = None):
        self.store = store
        self._policy = policy
        self.events = events
        self._cache: dict[str, tuple[float, str, GuildConfig, list[str]]] = {}

    def invalidate(self, guild_id: str | None = None) -> None:
        if guild_id is None:
            self._cache.clear()
        else:
            self._cache.pop(str(guild_id), None)

    def resolve(self, guild_id: str) -> tuple[str, GuildConfig, list[str]]:
        """Status, effective config and clamp warnings of a server."""
        guild_id = str(guild_id)
        policy: Policy = self._policy()
        cached = self._cache.get(guild_id)
        if cached and cached[0] > time.monotonic():
            return cached[1], cached[2], cached[3]
        row = self.store.guild(guild_id)
        file_entry = policy.file_guild(guild_id)
        if guild_id in {str(g) for g in policy.data.onboarding.deny}:
            status = "blocked"
        elif file_entry is not None:
            status = "active" if not row or row["status"] != "left" else "left"
        else:
            status = row["status"] if row else "pending"
        max_tier = (row or {}).get("max_tier") or (file_entry or {}).get("max_tier") \
            or policy.data.guild_defaults.get("max_tier")
        config, warnings = guilds.effective(
            policy.data.guild_defaults, file_entry, (row or {}).get("config") or {},
            max_tier=max_tier, allowed_models=policy.data.allowed_models)
        self._cache[guild_id] = (time.monotonic() + 5, status, config, warnings)
        return status, config, warnings

    def place(self, guild_id: str | None, channel_id: str | None, parent_id: str | None = None,
              user_id: str | None = None) -> Place:
        if guild_id is None:
            policy: Policy = self._policy()
            tier = policy.data.dm.users.get(str(user_id), policy.data.dm.default_tier) \
                if user_id is not None else None
            return Place(None, channel_id, parent_id, None, "active", tier)
        status, config, _ = self.resolve(guild_id)
        return Place(str(guild_id), None if channel_id is None else str(channel_id),
                     None if parent_id is None else str(parent_id), config, status)

    def joined(self, guild_id: str, name: str) -> str:
        """Record a join; returns the resulting status (pending, active, blocked)."""
        policy: Policy = self._policy()
        onboarding = policy.data.onboarding
        status = "pending"
        max_tier = None
        if str(guild_id) in {str(g) for g in onboarding.deny}:
            status = "blocked"
        elif policy.file_guild(guild_id) is not None:
            status = "active"
        elif onboarding.mode == "allowlist" and str(guild_id) in {str(g) for g in onboarding.allow}:
            status, max_tier = "active", onboarding.max_tier
        existing = self.store.guild(guild_id)
        if existing and existing["status"] in ("active", "blocked") and status == "pending":
            status = existing["status"]  # rejoining keeps an earlier decision
        self.store.upsert_guild(guild_id, name=name, status=status, max_tier=max_tier, joined=True)
        self.store.audit("discord", "guild.join", guild_id=str(guild_id), detail={"status": status})
        self.invalidate(guild_id)
        if self.events:
            self.events.publish("guilds", "joined", {"name": name, "status": status}, str(guild_id))
        return status

    def left(self, guild_id: str) -> None:
        if self.store.guild(guild_id):
            self.store.upsert_guild(guild_id, status="left")
        self.store.audit("discord", "guild.leave", guild_id=str(guild_id))
        self.invalidate(guild_id)
        if self.events:
            self.events.publish("guilds", "left", {}, str(guild_id))


@dataclass
class Daemon:
    config: AgentConfig
    paths: Paths
    policy: Policy
    profiles: Profiles
    store: Store
    events: EventLog
    surface: str = "discord"
    runtime: Runtime = field(init=False)
    backend: PiRpcBackend = field(init=False)
    hub: EventHub = field(init=False)
    registry: GuildRegistry = field(init=False)
    started_at: float = field(default_factory=time.time)
    build: str = field(default_factory=checkout_sha)
    _denylist: Denylist | None = field(default=None, init=False)
    _policy_mtime: float = field(default=0.0, init=False)
    app_owners: frozenset[str] = field(default=frozenset(), init=False)
    _recent: dict[str, deque] = field(default_factory=lambda: defaultdict(deque), init=False)

    def __post_init__(self) -> None:
        self._policy_mtime = self._mtime(self.paths.policy_file)
        self.runtime = Runtime.load(self.config, self.paths)
        self.hub = EventHub(self.store)
        self.registry = GuildRegistry(self.store, lambda: self.policy, self.hub)
        self.backend = PiRpcBackend(
            self.make_worker,
            max_workers=int(env_float("DAGENT_MAX_WORKERS", 4)),
            idle_ttl=env_float("DAGENT_WORKER_IDLE_S", 1200),
            max_age=env_float("DAGENT_WORKER_MAX_AGE_S", 5 * 3600),
            run_dir=self.paths.run / "sessions",
        )

    @classmethod
    def open(cls, config: AgentConfig, paths: Paths, surface: str = "discord",
             allow_example_policy: bool = False) -> Daemon:
        policy_file = paths.policy_file
        if policy_file == paths.example_policy and not allow_example_policy:
            raise SystemExit(f"no instance policy: run `discord-agent setup`, or copy "
                             f"config/policy.example.yaml to {paths.home / 'policy.yaml'}")
        names = list(config.profiles)
        daemon = cls(config=config, paths=paths, policy=Policy.load(policy_file),
                     profiles=Profiles.load(paths.profiles_file, names),
                     store=Store(paths.state_db), events=EventLog(paths.audit), surface=surface)
        daemon.runtime.render_all()
        return daemon

    # -- policy ------------------------------------------------------------------

    @staticmethod
    def _mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except FileNotFoundError:
            return 0.0

    def set_app_owners(self, owner_ids: list[str]) -> None:
        """Record the Discord application's owners; they act as owners while policy.yaml
        lists none (the token already gives its holder full control of the bot)."""
        self.app_owners = frozenset(str(o) for o in owner_ids)
        self.policy.app_owners = self.app_owners
        self.registry.invalidate()

    def refresh_policy(self, force: bool = False) -> bool:
        """Reload policy.yaml when it changed on disk; a broken file keeps the old one."""
        path = self.paths.policy_file
        mtime = self._mtime(path)
        if mtime == self._policy_mtime and not force:
            return False
        self._policy_mtime = mtime
        try:
            policy = Policy.load(path)
            policy.app_owners = self.app_owners
            self.policy = policy
        except PolicyError:
            log.exception("policy reload failed; keeping the previous policy")
            return False
        self.registry.invalidate()
        self.events.record("policy_reload")
        self.hub.publish("policy", "reloaded", {"source": str(path)})
        return True

    def place(self, guild_id: str | None, channel_id: str | None, parent_id: str | None = None,
              user_id: str | None = None) -> Place:
        return self.registry.place(guild_id, channel_id, parent_id, user_id)

    def invoke_defaults(self) -> dict[str, str]:
        return {t.name: t.invoke_default for t in self.config.tiers}

    def hidden_tiers(self) -> set[str]:
        return {t.name for t in self.config.tiers if t.require_hidden}

    def locale(self, place: Place | None) -> str:
        if place is not None and place.guild is not None and place.guild.locale:
            return place.guild.locale
        return self.config.locale

    # -- quotas ------------------------------------------------------------------

    def check_quota(self, place: Place, tier: str, user_id: str, *, admin: bool = False) -> None:
        """Raise QuotaExceeded when this prompt would go over a limit."""
        if self.policy.is_owner(user_id):
            return
        limits = place.guild.limits if place.guild else None
        hourly = min([v for v in (self.policy.per_user_per_hour(tier),
                                  limits.per_user_per_hour if limits else None) if v] or [0])
        if hourly and not admin:
            now = time.time()
            recent = self._recent[f"{place.guild_id}:{tier}:{user_id}"]
            while recent and recent[0] < now - 3600:
                recent.popleft()
            if len(recent) >= hourly:
                wait = int(recent[0] + 3600 - now) // 60 + 1
                raise QuotaExceeded("router.rate_limited", limit=hourly, minutes=wait)
            recent.append(now)
        if limits and place.guild_id:
            if limits.daily_prompts or limits.daily_cost_usd:
                used = self.store.usage_since(time.time() - DAY_S, guild_id=place.guild_id)
                if limits.daily_prompts and used["sessions"] >= limits.daily_prompts:
                    raise QuotaExceeded("router.quota_prompts", limit=limits.daily_prompts)
                if limits.daily_cost_usd and used["cost"] >= limits.daily_cost_usd:
                    raise QuotaExceeded("router.quota_cost", limit=limits.daily_cost_usd)

    def check_workers(self, place: Place, session_id: str) -> None:
        limits = place.guild.limits if place.guild else None
        if not limits or not limits.max_concurrent_workers or not place.guild_id:
            return
        if self.backend.get(session_id) is not None:
            return
        live = [s for s in self.backend.session_ids()
                if (row := self.store.session(s)) is not None and row.guild_id == place.guild_id]
        if len(live) >= limits.max_concurrent_workers:
            raise QuotaExceeded("router.busy_workers", limit=limits.max_concurrent_workers)

    # -- models and workers -------------------------------------------------

    def model_choice(self, tier: str, profile: str, channel_id: str | None,
                     user_id: str | None, guild_id: str | None = None) -> tuple[ModelChoice, bool]:
        """The model for new workers, and whether a runtime override set it."""
        override = self.store.model_override(tier, profile)
        if override:
            return ModelChoice(model=override[0], thinking=override[1]), True
        if guild_id:
            _, config, _ = self.registry.resolve(guild_id)
            pick = config.models.get(profile)
            if pick:
                return ModelChoice(model=pick.model, thinking=pick.thinking), True
        return self.profiles.resolve(tier, profile, channel_id, user_id, guild_id), False

    def title_model(self, tier: str) -> str:
        """The model that names threads; the tier's first profile's model when the
        configured one's provider has no login in this tier."""
        from discord_agent import providers

        configured = self.profiles.title_model(tier)
        provider = providers.provider_of(configured)
        if provider is None or provider in providers.available(self.paths.agent_dir(tier)):
            return configured
        choice, _ = self.model_choice(tier, next(iter(self.config.profiles)), None, None)
        return choice.model

    def surface_of(self, session: SessionRow) -> str:
        return session.surface if session.surface in execmode.HARD_CEILINGS else self.surface

    def spec_for(self, session: SessionRow) -> SessionSpec:
        choice, _ = self.model_choice(session.tier, session.profile, session.channel_id,
                                      session.created_by, session.guild_id)
        surface = self.surface_of(session)
        mode = self.profiles.resolve_exec(session.tier, session.profile, surface,
                                          session.channel_id, session.created_by, session.guild_id)
        execmode.check_ceiling(self.config, session.tier, surface, mode)
        return SessionSpec(tier=session.tier, profile=session.profile, exec_mode=mode,
                           model=choice.model, thinking=choice.thinking,
                           workspace=session.workspace or "default")

    def scope_for(self, session: SessionRow | None) -> dict[str, str | None]:
        if session is None:
            return {"surface": self.surface}
        scope: dict[str, str | None] = {"surface": self.surface_of(session),
                                        "guild": session.guild_id, "channel": session.channel_id,
                                        "label": session.label}
        if session.guild_id:
            _, config, _ = self.registry.resolve(session.guild_id)
            if config.memory.read_global:
                scope["memory_global"] = "1"
        return scope

    async def memory_note(self, tier: str, scope: dict[str, str | None]) -> str:
        """The place's notes as a prompt section; empty (and logged) when unavailable."""
        try:
            data = await memory_call("memory_list", {"limit": 40}, tier=tier, scope=scope)
        except MemoryClientError as error:
            log.warning("memory unavailable: %s", error)
            return ""
        chosen, others = memory_injectable(data.get("notes") or [], tier)
        return memory_digest(chosen, others=others)

    def placement(self, session: SessionRow | None, session_id: str) -> launch.Placement:
        surface = self.surface_of(session) if session else self.surface
        root, writable = None, False
        if session and session.workspace and session.workspace in self.config.workspaces:
            ws = self.config.workspaces[session.workspace]
            root, writable = os.path.expanduser(ws.root), ws.writable
        return launch.Placement(surface=surface, guild_id=session.guild_id if session else None,
                                session_id=session_id, workspace_root=root,
                                workspace_writable=writable)

    def session_file(self, session: SessionRow) -> Path | None:
        """The Pi session file of a session (for forks), if it exists."""
        folder = self.paths.sessions(session.tier, self.placement(session, session.id).place)
        found = sorted(folder.glob(f"*{session.id}*.jsonl"))
        return found[-1] if found else None

    async def make_worker(self, session_id: str, spec: SessionSpec,
                          ctx: LaunchContext | None = None) -> PiWorker:
        session = self.store.session(session_id)
        surface = self.surface_of(session) if session else self.surface
        execmode.check_ceiling(self.config, spec.tier, surface, spec.exec_mode)
        scope = self.scope_for(session)
        token = auth.mint(auth.load_key(), spec.tier, session_id,
                          ttl_s=int(self.backend.max_age) + TOKEN_GRACE_S,
                          exec_mode=spec.exec_mode, scope=scope)
        placement = self.placement(session, session_id)
        fork_from = None
        source_id = (ctx.fork_from if ctx is not None and ctx.fork_from else None) or (
            session.forked_from if session is not None else None)
        if source_id and session is not None and self.session_file(session) is None:
            source = self.store.session(source_id)  # first start of a fork: copy history
            fork_from = self.session_file(source) if source else None
        argv = launch.pi_argv(self.runtime, spec, rpc=True, placement=placement,
                              memory_note=await self.memory_note(spec.tier, scope),
                              fork_from=fork_from)
        env = launch.pi_env(self.runtime, spec, token, placement=placement)
        return PiWorker(argv, self.paths.workspace(spec.tier), env)

    # -- sessions ---------------------------------------------------------------

    def new_session(self, *, tier: str, profile: str, guild_id: str | None,
                    channel_id: str | None, created_by: str, title: str,
                    thread_id: str | None = None, session_id: str | None = None,
                    label: str | None = None, surface: str | None = None,
                    workspace: str | None = None, forked_from: str | None = None) -> SessionRow:
        surface = surface or self.surface
        session_id = session_id or f"{surface}-{uuid.uuid4().hex[:12]}"
        row = self.store.create_session(
            session_id, tier=tier, profile=profile, surface=surface, guild_id=guild_id,
            channel_id=channel_id, thread_id=thread_id, created_by=created_by,
            knowledge_sha=self.build, title=title, label=label, workspace=workspace,
            forked_from=forked_from)
        self.events.record("session", session=session_id, tier=tier, profile=profile,
                           guild=guild_id, channel=channel_id, thread=thread_id, user=created_by)
        self.hub.publish("sessions", "created", {"session": session_id, "tier": tier,
                                                 "profile": profile, "title": title[:80]}, guild_id)
        return row

    async def prompt(self, session: SessionRow, text: str, sink: Sink,
                     images: list[dict] | None = None, spec: SessionSpec | None = None, *,
                     when_busy: WhenBusy = "follow_up", user_id: str | None = None,
                     ctx: LaunchContext | None = None) -> SessionSpec:
        """Start (or queue) a turn; raises PoolError or ExecModeError before any work."""
        spec = spec or self.spec_for(session)
        started = self.backend.get(session.id) is None
        worker = await self.backend.acquire(session.id, spec, ctx)
        if started:
            self.hub.publish("workers", "started", {"session": session.id, "model": spec.model,
                                                    "tier": spec.tier}, session.guild_id)
        self.store.touch(session.id)
        await worker.submit(text, LoggingSink(sink, self, session, spec, user_id), images,
                            when_busy=when_busy)
        return spec

    async def release_place(self, guild_id: str | None, channel_id: str | None,
                            scope: str) -> list[str]:
        """Close idle workers whose notes just changed, so they restart with them."""
        ids = set()
        for session_id in self.backend.session_ids():
            row = self.store.session(session_id)
            if row is None:
                continue
            if (scope == "global" or (scope == "server" and row.guild_id == guild_id)
                    or (scope == "channel" and row.channel_id == channel_id)):
                ids.add(session_id)
        return await self.backend.release_sessions(ids)

    async def reap(self) -> list[str]:
        gone = await self.backend.reap()
        for session_id in gone:
            self.hub.publish("workers", "stopped", {"session": session_id, "reason": "idle"})
        return gone

    def denylist(self) -> Denylist:
        if self._denylist is None:
            self._denylist = self.runtime.denylist()
        return self._denylist

    def reload_denylist(self) -> None:
        self._denylist = None

    def record_usage(self, session: SessionRow, spec: SessionSpec, usage: Usage,
                     user_id: str | None) -> None:
        self.store.add_usage(guild_id=session.guild_id, channel_id=session.channel_id,
                             user_id=user_id or session.created_by, session_id=session.id,
                             tier=spec.tier, profile=spec.profile, model=usage.model or spec.model,
                             input=usage.input, output=usage.output, cache_read=usage.cache_read,
                             cache_write=usage.cache_write, cost=usage.cost,
                             surface=self.surface_of(session))
        self.hub.publish("usage", "call", {"session": session.id, "model": usage.model or spec.model,
                                           "input": usage.input, "output": usage.output,
                                           "cost": usage.cost}, session.guild_id)


class LoggingSink:
    """Logs tool calls, usage and outcomes of a turn, then forwards every event."""

    def __init__(self, inner: Sink, daemon: Daemon, session: SessionRow, spec: SessionSpec,
                 user_id: str | None):
        self.inner = inner
        self.daemon = daemon
        self.session = session
        self.spec = spec
        self.user_id = user_id
        self.started = time.monotonic()

    async def on_event(self, event: TurnEvent) -> None:
        events, hub, sid = self.daemon.events, self.daemon.hub, self.session.id
        if event.kind == "tool_end" and event.tool is not None:
            events.record("tool", session=sid, tool=event.tool.name, args=event.tool.args,
                          error=event.tool.result_text[:300] if event.tool.is_error else None,
                          ms=round(event.tool.duration_ms or 0))
            hub.publish("workers", "tool_end", {"session": sid, "tool": event.tool.name,
                                                "error": event.tool.is_error,
                                                "ms": round(event.tool.duration_ms or 0)},
                        self.session.guild_id)
        elif event.kind == "usage" and event.usage is not None:
            try:
                self.daemon.record_usage(self.session, self.spec, event.usage, self.user_id)
            except Exception:  # noqa: BLE001 - accounting must not break the turn
                log.exception("usage record failed")
        elif event.kind == "done":
            seconds = round(time.monotonic() - self.started, 1)
            events.record("turn", session=sid, outcome=event.outcome, seconds=seconds,
                          error=event.text if event.outcome in ("error", "exited") else None)
            hub.publish("workers", "turn", {"session": sid, "outcome": event.outcome,
                                            "seconds": seconds}, self.session.guild_id)
        await self.inner.on_event(event)


__all__ = ["Daemon", "GuildRegistry", "LoggingSink", "PoolError", "QuotaExceeded"]
