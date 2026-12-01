"""Scheduled prompts and reminders, run by the daemon.

A job targets one channel of one server. Its tier is fixed when it is created (the
target channel's tier) and every run checks again before doing anything:

- the server is still active and its scheduler enabled;
- the creator is still an owner or a server admin;
- the target channel's tier is not below the job's (otherwise the job pauses and the
  creator is told);
- quotas and the exec ceiling of the ``schedule`` surface.

Runs are idempotent: a run's id is ``<job>:<scheduled time>``, stored before it starts,
so a restart never posts the same slot twice. Missed slots follow the job's misfire
policy (``skip``, ``run_once``). A model-backed run posts only its final answer (with a
header naming the job); heartbeats post nothing when the answer is ``NOTHING_TO_REPORT``.
Reminders post their text without the model.

The job/run model maps onto durable tasks (Pi Durable ``defineTask``) if the agent
backend changes: a job is a task sleeping until ``next_run_at``, a run id is the
idempotent request id.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from discord_agent import execmode
from discord_agent import policy as pol
from discord_agent.agent.events import TurnEvent
from discord_agent.gateway import render
from discord_agent.i18n import t
from discord_agent.scheduler import cron
from discord_agent_tools import tiers

log = logging.getLogger(__name__)

SENTINEL = "NOTHING_TO_REPORT"
LLM_KINDS = ("cron", "interval", "once", "heartbeat")
MISFIRE = ("skip", "run_once")
SESSION_MODES = ("fresh", "persistent")


class JobError(ValueError):
    pass


class JobDelivery(Protocol):
    async def post(self, guild_id: str | None, channel_id: str, text: str, *,
                   thread_name: str | None = None) -> tuple[str, str]: ...
    async def is_guild_admin(self, guild_id: str, user_id: str) -> bool: ...
    async def notify(self, user_id: str, text: str) -> None: ...


class CollectSink:
    """Collects a turn's answer (scheduled runs post only the final result)."""

    def __init__(self) -> None:
        self.answer = ""
        self.outcome = ""
        self.error = ""
        self.done = asyncio.Event()

    async def on_event(self, event: TurnEvent) -> None:
        if event.kind == "answer":
            self.answer = event.text
        elif event.kind == "done":
            self.outcome, self.error = event.outcome, event.text
            self.done.set()


@dataclass
class Scheduler:
    daemon: Any                               # discord_agent.daemon.Daemon
    delivery: JobDelivery | None = None
    clock: Callable[[], float] = time.time
    poll_s: float = 30.0
    run_timeout_s: float = 900.0
    _wake: asyncio.Event = field(default_factory=asyncio.Event)
    _tasks: set[asyncio.Task] = field(default_factory=set)

    @property
    def store(self):
        return self.daemon.store

    # -- creation and control ------------------------------------------------------

    def create(self, *, created_by: str, guild_id: str | None, channel_id: str, kind: str,
               spec: str, prompt: str, name: str | None = None, tz: str | None = None,
               profile: str | None = None, via: str = "slash", delivery: str = "channel",
               session_mode: str = "fresh", misfire: str = "run_once",
               parent_id: str | None = None, is_admin: bool = False,
               pending: bool = False) -> dict:
        daemon = self.daemon
        if kind not in cron.KINDS:
            raise JobError(f"kind must be one of {cron.KINDS}")
        if misfire not in MISFIRE:
            raise JobError(f"misfire must be one of {MISFIRE}")
        if session_mode not in SESSION_MODES:
            raise JobError(f"session_mode must be one of {SESSION_MODES}")
        if not daemon.config.scheduler.enabled:
            raise JobError("the scheduler is disabled")
        place = daemon.place(guild_id, channel_id, parent_id, created_by)
        tier = pol.audience_tier(place)
        if tier is None:
            raise JobError("the bot is not enabled in that channel")
        owner = daemon.policy.is_owner(created_by)
        if place.guild is not None:
            config = place.guild.scheduler
            if not config.enabled:
                raise JobError("scheduling is disabled in this server")
            if not (owner or is_admin) and kind != "remind":
                raise JobError("only server admins can schedule tasks")
            if kind in LLM_KINDS and not owner and not config.admins_may_schedule_llm:
                raise JobError("only the bot's owners can schedule model runs in this server")
            if self.store.count_jobs(guild_id) >= config.max_jobs:
                raise JobError(f"this server already has {config.max_jobs} scheduled tasks")
            min_gap = max(config.min_interval_s, daemon.config.scheduler.min_interval_s)
        else:
            if kind in LLM_KINDS and not owner:
                raise JobError("only the bot's owners can schedule model runs in DMs")
            min_gap = daemon.config.scheduler.min_interval_s
        tz = tz or (place.guild.timezone if place.guild and place.guild.timezone else None) \
            or daemon.config.timezone
        now = self.clock()
        try:
            first = cron.first_run(kind, spec, tz, now)
            gap = cron.min_interval(kind, spec, tz, now)
        except cron.ScheduleError as error:
            raise JobError(str(error)) from error
        if gap < min_gap:
            raise JobError(f"runs must be at least {int(min_gap // 60)} minutes apart")
        if kind in LLM_KINDS:
            profile = profile or pol.default_profile(daemon.policy, place,
                                                     daemon.config.default_profile)
            if profile not in daemon.config.profiles:
                raise JobError(f"unknown profile {profile!r}")
        if not prompt.strip():
            raise JobError("a scheduled task needs a prompt or reminder text")
        job = self.store.create_job({
            "id": f"j{time.strftime('%m%d')}-{secrets.token_hex(3)}",
            "name": (name or prompt.splitlines()[0])[:80], "guild_id": guild_id,
            "channel_id": str(parent_id or channel_id) if delivery != "thread_here"
            else str(channel_id),
            "delivery": "channel" if delivery == "thread_here" else delivery,
            "kind": kind, "spec": spec, "tz": tz, "prompt": prompt[:4000], "profile": profile,
            "tier": tier, "session_mode": session_mode, "created_by": str(created_by),
            "created_via": via, "status": "pending_confirm" if pending else "active",
            "next_run_at": first, "misfire": misfire,
            "notify": "nonempty" if kind == "heartbeat" else "always"})
        self.store.audit(str(created_by), "job.create", guild_id=guild_id, target=job["id"],
                         detail={"kind": kind, "spec": spec, "via": via, "tier": tier})
        daemon.hub.publish("jobs", "created", {"job": job["id"], "kind": kind,
                                               "next": first, "status": job["status"]}, guild_id)
        self._wake.set()
        return job

    def set_status(self, job_id: str, status: str, actor: str) -> dict:
        job = self.store.job(job_id)
        if job is None:
            raise JobError(f"no job {job_id}")
        values: dict[str, Any] = {"status": status}
        if status == "active":
            now = self.clock()
            values["failures"] = 0
            if job["next_run_at"] is None or job["next_run_at"] < now:
                try:
                    values["next_run_at"] = cron.first_run(job["kind"], job["spec"], job["tz"], now)
                except cron.ScheduleError as error:
                    raise JobError(str(error)) from error
        self.store.update_job(job_id, **values)
        self.store.audit(actor, f"job.{status}", guild_id=job["guild_id"], target=job_id)
        self.daemon.hub.publish("jobs", status, {"job": job_id}, job["guild_id"])
        self._wake.set()
        updated = self.store.job(job_id)
        assert updated is not None
        return updated

    def delete(self, job_id: str, actor: str) -> bool:
        job = self.store.job(job_id)
        if job is None:
            return False
        self.store.delete_job(job_id)
        self.store.audit(actor, "job.delete", guild_id=job["guild_id"], target=job_id)
        self.daemon.hub.publish("jobs", "deleted", {"job": job_id}, job["guild_id"])
        return True

    async def run_now(self, job_id: str, actor: str) -> str:
        job = self.store.job(job_id)
        if job is None:
            raise JobError(f"no job {job_id}")
        self.store.audit(actor, "job.run_now", guild_id=job["guild_id"], target=job_id)
        run_id = f"{job_id}:manual-{int(self.clock())}"
        self._spawn(self.fire(job, self.clock(), run_id=run_id))
        return run_id

    # -- the loop ---------------------------------------------------------------------

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def run_forever(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - the loop must survive one bad job
                log.exception("scheduler tick failed")
            upcoming = self.store.next_job_time()
            wait = self.poll_s if upcoming is None else min(self.poll_s, max(upcoming - self.clock(), 0.5))
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), wait)

    async def tick(self) -> list[str]:
        """Claim due jobs, set their next time, and start their runs."""
        now = self.clock()
        started = []
        for job in self.store.claim_due_jobs(now):
            scheduled_for = job["next_run_at"] or now
            try:
                nxt = cron.next_run(job["kind"], job["spec"], job["tz"], scheduled_for, now)
            except cron.ScheduleError as error:
                self.store.update_job(job["id"], status="failed")
                log.warning("job %s has a bad spec: %s", job["id"], error)
                continue
            claimed = self.store.job(job["id"])
            self.store.update_job(job["id"], next_run_at=nxt,
                                  status=(claimed or job)["status"] if nxt is not None else "done")
            late = now - scheduled_for
            if late > job["grace_s"] and job["misfire"] == "skip":
                self.store.add_run({"id": f"{job['id']}:{int(scheduled_for)}", "job_id": job["id"],
                                    "scheduled_for": scheduled_for, "outcome": "missed"})
                continue
            started.append(job["id"])
            self._spawn(self.fire(job, scheduled_for))
        return started

    # -- one run --------------------------------------------------------------------------

    async def _still_allowed(self, job: dict) -> str | None:
        """Why this run must not happen (and the job pauses), or None."""
        daemon = self.daemon
        if not daemon.config.scheduler.enabled:
            return "scheduler disabled"
        place = daemon.place(job["guild_id"], job["channel_id"], None, job["created_by"])
        if job["guild_id"] and (place.status != "active" or place.guild is None
                                or not place.guild.scheduler.enabled):
            return "server not active or scheduling disabled"
        audience = pol.audience_tier(place)
        if audience is None or tiers.rank(audience) < tiers.rank(job["tier"]):
            return "tier"
        creator = job["created_by"]
        if job["kind"] != "remind" and not daemon.policy.is_owner(creator) and job["guild_id"]:
            admin = pol.is_guild_admin(daemon.policy, place, creator)
            if not admin and self.delivery is not None:
                admin = await self.delivery.is_guild_admin(job["guild_id"], creator)
            if not admin:
                return "creator is no longer an admin"
        if job["kind"] in LLM_KINDS:
            mode = daemon.profiles.resolve_exec(job["tier"], job["profile"], "schedule",
                                                job["channel_id"], creator, job["guild_id"])
            try:
                execmode.check_ceiling(daemon.config, job["tier"], "schedule", mode)
            except execmode.ExecModeError as error:
                return str(error)
        return None

    async def fire(self, job: dict, scheduled_for: float, run_id: str | None = None) -> str:
        run_id = run_id or f"{job['id']}:{int(scheduled_for)}"
        if self.store.running(job["id"]) and job["overlap"] == "skip":
            self.store.add_run({"id": run_id, "job_id": job["id"], "scheduled_for": scheduled_for,
                                "outcome": "skipped_overlap"})
            return "skipped_overlap"
        existing = [r for r in self.store.runs(job["id"], 5) if r["id"] == run_id]
        if existing:
            return "duplicate"
        self.store.add_run({"id": run_id, "job_id": job["id"], "scheduled_for": scheduled_for,
                            "started_at": self.clock()})
        outcome, message_id, error = "error", None, None
        try:
            reason = await self._still_allowed(job)
            if reason:
                outcome = "paused"
                await self._pause(job, reason)
            elif job["kind"] == "remind":
                outcome, message_id = "posted", await self._post(job, t(
                    "remind.posted", self._locale(job), text=job["prompt"]))
            else:
                outcome, message_id, error = await self._run_model(job, run_id)
        except Exception as exc:  # noqa: BLE001 - recorded on the run
            log.exception("job %s failed", job["id"])
            error = str(exc)[:300]
        self.store.update_run(run_id, finished_at=self.clock(), outcome=outcome,
                              message_id=message_id, error=error)
        failures = 0 if outcome in ("posted", "quiet", "paused") else (job["failures"] or 0) + 1
        values: dict[str, Any] = {"last_run_at": scheduled_for, "failures": failures}
        if failures >= job["max_failures"]:
            values["status"] = "paused"
        self.store.update_job(job["id"], **values)
        self.daemon.hub.publish("jobs", "run", {"job": job["id"], "run": run_id,
                                                "outcome": outcome, "error": error},
                                job["guild_id"])
        return outcome

    def _locale(self, job: dict) -> str:
        return self.daemon.locale(self.daemon.place(job["guild_id"], job["channel_id"]))

    async def _pause(self, job: dict, reason: str) -> None:
        self.store.update_job(job["id"], status="paused")
        self.store.audit("scheduler", "job.paused", guild_id=job["guild_id"], target=job["id"],
                         detail={"reason": reason})
        if self.delivery is not None:
            with contextlib.suppress(Exception):
                text = t("schedule.paused_tier", self._locale(job), name=job["name"]) \
                    if reason == "tier" else f"⏸️ `{job['name']}`: {reason}"
                await self.delivery.notify(job["created_by"], text)

    async def _post(self, job: dict, text: str, thread_name: str | None = None) -> str | None:
        if self.delivery is None:
            return None
        message_id, _ = await self.delivery.post(job["guild_id"], job["channel_id"], text,
                                                 thread_name=thread_name)
        return message_id

    async def _run_model(self, job: dict, run_id: str) -> tuple[str, str | None, str | None]:
        daemon = self.daemon
        place = daemon.place(job["guild_id"], job["channel_id"], None, job["created_by"])
        daemon.check_quota(place, job["tier"], job["created_by"], admin=True)
        session = daemon.store.session(job["session_id"]) if job["session_id"] else None
        if session is None:
            session = daemon.new_session(
                tier=job["tier"], profile=job["profile"], guild_id=job["guild_id"],
                channel_id=job["channel_id"], created_by=job["created_by"],
                title=f"schedule: {job['name']}", surface="schedule",
                label=f"schedule {job['name']}")
            if job["session_mode"] == "persistent":
                daemon.store.update_job(job["id"], session_id=session.id)
        daemon.store.update_run(run_id, session_id=session.id)
        sink = CollectSink()
        await daemon.prompt(session, job["prompt"], sink, when_busy="follow_up",
                            user_id=job["created_by"])
        await asyncio.wait_for(sink.done.wait(), self.run_timeout_s)
        if sink.outcome != "answered":
            return sink.outcome or "error", None, sink.error or sink.outcome
        answer = sink.answer.strip()
        if job["notify"] == "nonempty" and (not answer or answer == SENTINEL):
            return "quiet", None, None
        header = t("sink.scheduled_header", self._locale(job), name=job["name"])
        parts, _ = render.prepare_answer(f"{header}\n{answer}")
        if self.delivery is None:
            return "posted", None, None
        thread_name = job["name"] if job["delivery"] == "new_thread" else None
        message_id, channel = await self.delivery.post(job["guild_id"], job["channel_id"],
                                                       parts[0], thread_name=thread_name)
        for part in parts[1:]:  # the rest follows where the first part went (its thread)
            await self.delivery.post(job["guild_id"], channel, part)
        return "posted", message_id, None
