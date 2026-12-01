"""Every administrative operation, in one place.

Discord admin commands (``/agent``, ``/model``, ``/schedule``), the admin HTTP API
(used by ``lazydcagent``) and the CLI call these methods with an ``Actor``; the service
decides what that actor may do and writes the audit log. Nothing here talks to
Discord directly: operations that need it go through the ``DiscordPort`` the gateway
provides (absent in tests and when the daemon runs without Discord).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import yaml

from discord_agent import guilds as guildmod
from discord_agent import policy as pol
from discord_agent.guilds import GUILD_STATUSES, GuildConfig
from discord_agent.memory_client import MemoryClientError
from discord_agent.memory_client import call as memory_call
from discord_agent.policy import Policy, PolicyError
from discord_agent.profiles import ModelChoice
from discord_agent.scheduler.runner import JobError, Scheduler
from discord_agent_tools import tiers


class AdminError(Exception):
    """A refused or failed operation; ``code`` is stable for API clients."""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class Actor:
    kind: str                      # local | owner | guild_admin
    user_id: str | None = None
    guild_ids: frozenset[str] = field(default_factory=frozenset)  # guild_admin: these only

    @property
    def name(self) -> str:
        return {"local": "local"}.get(self.kind, f"{self.kind}:{self.user_id}")

    @property
    def owner(self) -> bool:
        return self.kind in ("local", "owner")

    def may(self, guild_id: str | None) -> bool:
        return self.owner or (guild_id is not None and guild_id in self.guild_ids)


LOCAL = Actor("local")


class DiscordPort(Protocol):
    async def leave_guild(self, guild_id: str) -> bool: ...
    async def guild_channels(self, guild_id: str) -> list[dict]: ...
    def connected(self) -> bool: ...
    def latency_ms(self) -> float | None: ...


def _session(row: Any) -> dict:
    return dict(row.__dict__)


class AdminService:
    def __init__(self, daemon: Any, scheduler: Scheduler | None = None,
                 discord: DiscordPort | None = None):
        self.daemon = daemon
        self.scheduler = scheduler
        self.discord = discord

    @property
    def store(self):
        return self.daemon.store

    # -- helpers --------------------------------------------------------------------

    def _need_owner(self, actor: Actor) -> None:
        if not actor.owner:
            raise AdminError("forbidden", "only the bot's owners can do that", 403)

    def _need_guild(self, actor: Actor, guild_id: str | None) -> None:
        if not actor.may(guild_id):
            raise AdminError("forbidden", "you do not administer that server", 403)

    def _audit(self, actor: Actor, action: str, *, guild_id: str | None = None,
               target: str | None = None, detail: Any = None) -> None:
        self.store.audit(actor.name, action, guild_id=guild_id, target=target, detail=detail)
        self.daemon.hub.publish("audit", action, {"actor": actor.name, "target": target,
                                                  "detail": detail}, guild_id)

    # -- status -------------------------------------------------------------------------

    def status(self) -> dict:
        d = self.daemon
        workers = d.backend.snapshot()
        return {
            "name": d.config.branding.name, "build": d.build,
            "uptime_s": round(time.time() - d.started_at),
            "discord": {"connected": bool(self.discord and self.discord.connected()),
                        "latency_ms": self.discord.latency_ms() if self.discord else None},
            "workers": {"live": len(workers), "busy": sum(1 for w in workers if w["busy"]),
                        "max": d.backend.max_workers},
            "guilds": {s: len(self.store.guilds(s)) for s in GUILD_STATUSES},
            "jobs": {"active": len(self.store.jobs(status="active"))},
            "tiers": list(d.config.tier_names), "profiles": list(d.config.profiles),
            "backend": d.backend.name, "schema": self.store.schema_version,
        }

    # -- guilds -------------------------------------------------------------------------

    def _guild_view(self, guild_id: str, row: dict | None = None) -> dict:
        row = row or self.store.guild(guild_id) or {"guild_id": guild_id, "name": None,
                                                    "config": {}, "config_version": 0}
        status, config, warnings = self.daemon.registry.resolve(guild_id)
        managed = self.daemon.policy.file_guild(guild_id) is not None
        return {"id": guild_id, "name": row.get("name"), "status": status,
                "max_tier": config.max_tier, "managed": "file" if managed else "runtime",
                "config_version": row.get("config_version", 0), "overlay": row.get("config") or {},
                "joined_at": row.get("joined_at"), "registered_by": row.get("registered_by"),
                "warnings": warnings}

    def guilds(self, actor: Actor, status: str | None = None) -> list[dict]:
        rows = {r["guild_id"]: r for r in self.store.guilds()}
        for gid in self.daemon.policy.data.guilds:
            rows.setdefault(str(gid), None)
        out = [self._guild_view(gid, row) for gid, row in rows.items() if actor.may(gid)]
        return [g for g in out if status is None or g["status"] == status]

    def guild(self, actor: Actor, guild_id: str) -> dict:
        self._need_guild(actor, guild_id)
        if self.store.guild(guild_id) is None and self.daemon.policy.file_guild(guild_id) is None:
            raise AdminError("not_found", f"unknown server {guild_id}", 404)
        return self._guild_view(guild_id)

    def guild_effective(self, actor: Actor, guild_id: str) -> dict:
        self._need_guild(actor, guild_id)
        if self.store.guild(guild_id) is None and self.daemon.policy.file_guild(guild_id) is None:
            raise AdminError("not_found", f"unknown server {guild_id}", 404)
        status, config, warnings = self.daemon.registry.resolve(guild_id)
        return {"id": guild_id, "status": status, "config": config.model_dump(),
                "warnings": warnings}

    def guild_register(self, actor: Actor, guild_id: str, max_tier: str | None = None) -> dict:
        self._need_owner(actor)
        if max_tier is not None and max_tier not in tiers.names():
            raise AdminError("bad_tier", f"unknown tier {max_tier!r}")
        self.store.upsert_guild(guild_id, status="active", max_tier=max_tier,
                                registered_by=actor.name)
        self.daemon.registry.invalidate(guild_id)
        self._audit(actor, "guild.register", guild_id=guild_id, detail={"max_tier": max_tier})
        return self._guild_view(guild_id)

    def guild_set_status(self, actor: Actor, guild_id: str, status: str) -> dict:
        self._need_owner(actor)
        if status not in GUILD_STATUSES:
            raise AdminError("bad_status", f"status must be one of {GUILD_STATUSES}")
        self.store.upsert_guild(guild_id, status=status)
        self.daemon.registry.invalidate(guild_id)
        self._audit(actor, f"guild.{status}", guild_id=guild_id)
        return self._guild_view(guild_id)

    async def guild_leave(self, actor: Actor, guild_id: str) -> dict:
        self._need_owner(actor)
        if self.discord is None:
            raise AdminError("unavailable", "Discord is not connected", 503)
        left = await self.discord.leave_guild(guild_id)
        self.store.upsert_guild(guild_id, status="left")
        self.daemon.registry.invalidate(guild_id)
        self._audit(actor, "guild.leave", guild_id=guild_id, detail={"left": left})
        return self._guild_view(guild_id)

    def guild_patch(self, actor: Actor, guild_id: str, patch: dict,
                    if_match: int | None = None) -> dict:
        """Merge ``patch`` into a server's runtime overlay (validated and clamped)."""
        self._need_guild(actor, guild_id)
        if self.daemon.policy.file_guild(guild_id) is not None:
            raise AdminError("file_managed", "this server is managed in policy.yaml", 409)
        row = self.store.guild(guild_id)
        if row is None:
            raise AdminError("not_found", f"unknown server {guild_id}", 404)
        if "max_tier" in patch and not actor.owner:
            raise AdminError("forbidden", "only owners change max_tier", 403)
        overlay = guildmod.deep_merge(row["config"], patch)
        overlay = {k: v for k, v in overlay.items() if v is not None}
        try:
            GuildConfig.model_validate(overlay)
        except ValueError as error:
            raise AdminError("invalid", str(error)) from error
        version = self.store.set_guild_config(guild_id, overlay, expect_version=if_match)
        if version < 0:
            raise AdminError("conflict", "the configuration changed meanwhile; reload it", 412)
        self.daemon.registry.invalidate(guild_id)
        self._audit(actor, "guild.config", guild_id=guild_id, detail={"patch": patch})
        return self._guild_view(guild_id)

    async def guild_channels(self, actor: Actor, guild_id: str) -> list[dict]:
        self._need_guild(actor, guild_id)
        if self.discord is None:
            raise AdminError("unavailable", "Discord is not connected", 503)
        out = []
        for channel in await self.discord.guild_channels(guild_id):
            place = self.daemon.place(guild_id, channel["id"], channel.get("parent_id"))
            out.append({**channel, "tier": pol.audience_tier(place),
                        "mode": pol.channel_mode(place)})
        return out

    # -- policy -----------------------------------------------------------------------

    def policy_show(self, actor: Actor) -> dict:
        self._need_owner(actor)
        return {"source": self.daemon.policy.source,
                "policy": self.daemon.policy.data.model_dump()}

    def policy_validate(self, actor: Actor, text: str) -> dict:
        self._need_owner(actor)
        try:
            Policy.from_dict(yaml.safe_load(text) or {})
        except (yaml.YAMLError, ValueError, PolicyError) as error:
            return {"ok": False, "error": str(error)}
        return {"ok": True}

    def policy_reload(self, actor: Actor) -> dict:
        self._need_owner(actor)
        changed = self.daemon.refresh_policy(force=True)
        self._audit(actor, "policy.reload", detail={"changed": changed})
        return {"reloaded": changed}

    # -- sessions and workers ----------------------------------------------------------

    def sessions(self, actor: Actor, guild_id: str | None = None, active: bool = False,
                 limit: int = 100) -> list[dict]:
        if guild_id is not None:
            self._need_guild(actor, guild_id)
        elif not actor.owner:
            raise AdminError("forbidden", "name a server", 403)
        live = set(self.daemon.backend.session_ids())
        rows = self.store.sessions(guild_id=guild_id, limit=limit)
        out = []
        for row in rows:
            if active and row.id not in live:
                continue
            worker = self.daemon.backend.get(row.id)
            out.append({**_session(row), "worker": None if worker is None else
                        ("busy" if worker.busy else "idle")})
        return out

    def session(self, actor: Actor, session_id: str) -> dict:
        row = self.store.session(session_id)
        if row is None:
            raise AdminError("not_found", f"no session {session_id}", 404)
        self._need_guild(actor, row.guild_id)
        worker = self.daemon.backend.get(session_id)
        return {**_session(row), "worker": None if worker is None else
                ("busy" if worker.busy else "idle")}

    async def session_abort(self, actor: Actor, session_id: str) -> dict:
        row = self.session(actor, session_id)
        stopped = await self.daemon.backend.abort(session_id)
        self._audit(actor, "session.abort", guild_id=row["guild_id"], target=session_id)
        return {"aborted": stopped}

    async def session_release(self, actor: Actor, session_id: str) -> dict:
        row = self.session(actor, session_id)
        released = await self.daemon.backend.release(session_id)
        self._audit(actor, "session.release", guild_id=row["guild_id"], target=session_id)
        return {"released": released}

    def workers(self, actor: Actor) -> list[dict]:
        out = []
        for worker in self.daemon.backend.snapshot():
            row = self.store.session(worker["session"])
            guild_id = row.guild_id if row else None
            if actor.may(guild_id):
                out.append({**worker, "guild_id": guild_id,
                            "title": row.title if row else None})
        return out

    # -- jobs -------------------------------------------------------------------------

    def _scheduler(self) -> Scheduler:
        if self.scheduler is None:
            raise AdminError("unavailable", "the scheduler is not running", 503)
        return self.scheduler

    def _job(self, actor: Actor, job_id: str) -> dict:
        job = self.store.job(job_id)
        if job is None:
            raise AdminError("not_found", f"no job {job_id}", 404)
        self._need_guild(actor, job["guild_id"])
        return job

    def jobs(self, actor: Actor, guild_id: str | None = None, status: str | None = None) -> list[dict]:
        if guild_id is not None:
            self._need_guild(actor, guild_id)
        return [j for j in self.store.jobs(guild_id=guild_id, status=status) if actor.may(j["guild_id"])]

    def job(self, actor: Actor, job_id: str) -> dict:
        return self._job(actor, job_id)

    def job_create(self, actor: Actor, body: dict) -> dict:
        guild_id = body.get("guild_id")
        self._need_guild(actor, guild_id)
        created_by = actor.user_id or self.daemon.policy.operator() or "local"
        try:
            return self._scheduler().create(
                created_by=created_by, guild_id=guild_id, channel_id=str(body["channel_id"]),
                kind=body.get("kind", "cron"), spec=str(body["spec"]), prompt=str(body["prompt"]),
                name=body.get("name"), tz=body.get("tz"), profile=body.get("profile"),
                via="api", delivery=body.get("delivery", "channel"),
                session_mode=body.get("session_mode", "fresh"),
                misfire=body.get("misfire", "run_once"), is_admin=True)
        except KeyError as error:
            raise AdminError("invalid", f"missing field {error}") from error
        except JobError as error:
            raise AdminError("invalid", str(error)) from error

    def job_status(self, actor: Actor, job_id: str, status: str) -> dict:
        self._job(actor, job_id)
        try:
            return self._scheduler().set_status(job_id, status, actor.name)
        except JobError as error:
            raise AdminError("invalid", str(error)) from error

    def job_delete(self, actor: Actor, job_id: str) -> dict:
        self._job(actor, job_id)
        return {"deleted": self._scheduler().delete(job_id, actor.name)}

    async def job_run_now(self, actor: Actor, job_id: str) -> dict:
        self._job(actor, job_id)
        return {"run": await self._scheduler().run_now(job_id, actor.name)}

    def job_runs(self, actor: Actor, job_id: str, limit: int = 50) -> list[dict]:
        self._job(actor, job_id)
        return self.store.runs(job_id, limit)

    # -- drafts -------------------------------------------------------------------------

    def drafts(self, actor: Actor, status: str | None = None, guild_id: str | None = None) -> list[dict]:
        return [d for d in self.store.drafts(status=status, guild_id=guild_id)
                if actor.may(d.get("target_guild"))]

    def draft_reject(self, actor: Actor, draft_id: str) -> dict:
        draft = self.store.draft(draft_id)
        if draft is None:
            raise AdminError("not_found", f"no draft {draft_id}", 404)
        self._need_guild(actor, draft.get("target_guild"))
        if draft["status"] == "pending":
            self.store.update_draft(draft_id, status="cancelled")
        self._audit(actor, "draft.reject", guild_id=draft.get("target_guild"), target=draft_id)
        return self.store.draft(draft_id) or {}

    # -- memory ---------------------------------------------------------------------------

    async def memory(self, actor: Actor, guild_id: str | None = None, channel: str | None = None,
                     query: str | None = None, limit: int = 100) -> list[dict]:
        if guild_id is not None:
            self._need_guild(actor, guild_id)
        elif not actor.owner:
            raise AdminError("forbidden", "name a server", 403)
        try:
            data = await memory_call("memory_admin_list", {"guild": guild_id, "channel": channel,
                                                           "query": query, "limit": limit},
                                     tier=tiers.top(), scope={})
        except MemoryClientError as error:
            raise AdminError("unavailable", str(error), 503) from error
        return data.get("notes") or []

    async def memory_delete(self, actor: Actor, note_id: str, guild_id: str | None = None) -> dict:
        if guild_id is not None:
            self._need_guild(actor, guild_id)
        else:
            self._need_owner(actor)
        scope = {"guild": guild_id} if guild_id else {}
        try:
            result = await memory_call("memory_remove", {"note_id": note_id}, tier=tiers.top(),
                                       scope=scope)
        except MemoryClientError as error:
            raise AdminError("invalid", str(error)) from error
        self._audit(actor, "memory.remove", guild_id=guild_id, target=note_id)
        return result

    # -- usage, audit -------------------------------------------------------------------

    def usage(self, actor: Actor, *, since: float, until: float | None = None,
              guild_id: str | None = None, group_by: str = "guild") -> list[dict]:
        if group_by not in ("guild", "user", "model", "day", "tier"):
            raise AdminError("invalid", "group_by must be guild, user, model, day or tier")
        if guild_id is not None:
            self._need_guild(actor, guild_id)
        elif not actor.owner:
            raise AdminError("forbidden", "name a server", 403)
        return self.store.usage_report(since=since, until=until, guild_id=guild_id,
                                       group_by=group_by)

    def audit(self, actor: Actor, *, since: float | None = None, guild_id: str | None = None,
              limit: int = 100) -> list[dict]:
        if guild_id is not None:
            self._need_guild(actor, guild_id)
        elif not actor.owner:
            raise AdminError("forbidden", "name a server", 403)
        return self.store.audit_entries(since=since, guild_id=guild_id, limit=limit)

    # -- models -------------------------------------------------------------------------

    def models(self, actor: Actor) -> dict:
        self._need_owner(actor)
        d = self.daemon
        rows = []
        for tier in d.config.tier_names:
            for profile in d.config.profiles:
                try:
                    choice, overridden = d.model_choice(tier, profile, None, None)
                    mode = d.profiles.resolve_exec(tier, profile, "discord")
                    rows.append({"tier": tier, "profile": profile, "model": choice.model,
                                 "thinking": choice.thinking, "overridden": overridden,
                                 "exec_discord": mode})
                except ValueError as error:
                    rows.append({"tier": tier, "profile": profile, "error": str(error)})
        return {"models": rows, "overrides": self.store.model_overrides(),
                "allowed": d.policy.data.allowed_models}

    async def model_override(self, actor: Actor, tier: str, profile: str, model: str | None,
                             thinking: str | None = None) -> dict:
        self._need_owner(actor)
        d = self.daemon
        if tier not in d.config.tier_names or profile not in d.config.profiles:
            raise AdminError("invalid", "unknown tier or profile")
        if model is None:
            removed = self.store.clear_model_override(tier, profile)
            detail: dict[str, Any] = {"removed": removed}
        else:
            current, _ = d.model_choice(tier, profile, None, None)
            try:
                choice = ModelChoice(model=model.strip(), thinking=thinking or current.thinking)
            except ValueError as error:
                raise AdminError("invalid", str(error)) from error
            allowed = d.policy.data.allowed_models.get(tier)
            if allowed and choice.model not in allowed:
                raise AdminError("invalid", f"{choice.model} is not in allowed_models.{tier}")
            self.store.set_model_override(tier, profile, choice.model, choice.thinking, actor.name)
            detail = {"model": choice.model, "thinking": choice.thinking}
        closed = await d.backend.close_matching(lambda s: s.tier == tier and s.profile == profile)
        self._audit(actor, "model.override", target=f"{tier}/{profile}",
                    detail={**detail, "closed": len(closed)})
        return self.models(actor)

    # -- plugins --------------------------------------------------------------------------

    def plugins(self, actor: Actor) -> dict:
        self._need_owner(actor)
        rt = self.daemon.runtime
        return {
            "layers": rt.config.layers,
            "tools": [{"name": tool.name, "plugin": tool.plugin,
                       "tiers": sorted(tool.tiers) if tool.tiers is not None else None,
                       "exec_mode": tool.exec_mode, "daemon_only": tool.daemon_only}
                      for tool in rt.tools],
            "mcp_servers": sorted(rt.config.mcp_servers),
            "extensions": [e if isinstance(e, str) else e.path for e in rt.config.extensions],
            "workspaces": sorted(rt.config.workspaces),
        }
