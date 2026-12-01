"""Scheduled prompts and reminders: specs, creation rules, misfires, re-checks, runs."""

import asyncio
import time

import pytest
from conftest import needs_pi
from scripted_model import scripted_model, write_instance

from discord_agent.scheduler import cron
from discord_agent.scheduler.runner import JobError, Scheduler

POLICY = """
owners: [owner]
guild_defaults: {max_tier: team, default_tier: team, scheduler: {min_interval_s: 900}}
"""


class Delivery:
    def __init__(self):
        self.posts = []
        self.notes = []
        self.admins = {"boss"}

    async def post(self, guild_id, channel_id, text, *, thread_name=None):
        self.posts.append((guild_id, channel_id, text, thread_name))
        return f"m{len(self.posts)}", f"t{len(self.posts)}" if thread_name else channel_id

    async def is_guild_admin(self, guild_id, user_id):
        return user_id in self.admins

    async def notify(self, user_id, text):
        self.notes.append((user_id, text))


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def _scheduler(home, base_url="http://127.0.0.1:9/v1", policy=POLICY):
    from discord_agent import settings
    from discord_agent.config import paths
    from discord_agent.daemon import Daemon

    write_instance(home, base_url)
    (home / "policy.yaml").write_text(policy)
    daemon = Daemon.open(settings.load(home=home), paths())
    daemon.store.upsert_guild("111", status="active")
    clock = Clock(time.time())
    return Scheduler(daemon, delivery=Delivery(), clock=clock), daemon, clock


def test_specs():
    now = 1_800_000_000.0
    assert cron.duration("90s") == 90 and cron.duration("2h") == 7200
    assert cron.first_run("once", "in 30m", "UTC", now) == now + 1800
    assert cron.spec_kind("remind", "in 2h") == "once" and cron.spec_kind("remind", "0 9 * * *") == "cron"
    assert cron.min_interval("cron", "*/5 * * * *", "UTC", now) == 300
    assert cron.next_run("once", "in 1h", "UTC", now, now) is None
    nxt = cron.next_run("interval", "1h", "UTC", now - 10_000, now)
    assert now < nxt <= now + 3600  # missed slots are skipped, not replayed
    with pytest.raises(cron.ScheduleError):
        cron.first_run("cron", "61 * * * *", "UTC", now)
    with pytest.raises(cron.ScheduleError, match="past"):
        cron.first_run("once", "2000-01-01 00:00", "UTC", now)


def test_creation_rules(instance):
    scheduler, daemon, _ = _scheduler(instance)
    with pytest.raises(JobError, match="at least 15 minutes"):
        scheduler.create(created_by="owner", guild_id="111", channel_id="c1", kind="cron",
                         spec="*/5 * * * *", prompt="x")
    with pytest.raises(JobError, match="only server admins"):
        scheduler.create(created_by="u1", guild_id="111", channel_id="c1", kind="interval",
                         spec="1h", prompt="x")
    with pytest.raises(JobError, match="owners can schedule model runs"):
        scheduler.create(created_by="boss", guild_id="111", channel_id="c1", kind="interval",
                         spec="1h", prompt="x", is_admin=True)
    remind = scheduler.create(created_by="u1", guild_id="111", channel_id="c1", kind="remind",
                              spec="in 2h", prompt="stand up")
    assert remind["tier"] == "team" and remind["status"] == "active"
    job = scheduler.create(created_by="owner", guild_id="111", channel_id="c1", kind="cron",
                           spec="0 9 * * 1-5", prompt="daily digest", tz="Asia/Taipei")
    assert job["profile"] == "quick" and job["next_run_at"] > time.time()
    with pytest.raises(JobError, match="not enabled"):
        scheduler.create(created_by="owner", guild_id="222", channel_id="c1", kind="remind",
                         spec="in 1h", prompt="x")
    actions = [a["action"] for a in daemon.store.audit_entries()]
    assert actions.count("job.create") == 2


def test_reminders_post_without_the_model_and_runs_are_idempotent(instance):
    scheduler, daemon, clock = _scheduler(instance)
    job = scheduler.create(created_by="u1", guild_id="111", channel_id="c1", kind="remind",
                           spec="in 20m", prompt="stand up")
    clock.now += 1300

    async def tick_and_settle():
        started = await scheduler.tick()
        await asyncio.gather(*scheduler._tasks)
        return started

    assert asyncio.run(tick_and_settle()) == [job["id"]]
    outcome = asyncio.run(scheduler.fire(daemon.store.job(job["id"]), job["next_run_at"]))
    assert outcome == "duplicate"  # the same slot never posts twice
    assert len(scheduler.delivery.posts) == 1 and "stand up" in scheduler.delivery.posts[0][2]
    assert daemon.store.job(job["id"])["status"] == "done"
    assert [r["outcome"] for r in daemon.store.runs(job["id"])] == ["posted"]


def test_misfire_skip_and_tier_drop_pause(instance):
    scheduler, daemon, clock = _scheduler(instance)
    job = scheduler.create(created_by="owner", guild_id="111", channel_id="c1", kind="interval",
                           spec="1h", prompt="digest", misfire="skip")
    clock.now += 3600 * 5  # the daemon was down: far past the grace period
    assert asyncio.run(scheduler.tick()) == []
    assert daemon.store.runs(job["id"])[0]["outcome"] == "missed"
    assert daemon.store.job(job["id"])["next_run_at"] > clock.now
    # The target channel becomes less private than the job: the next run pauses it.
    daemon.store.set_guild_config("111", {"channels": {"c1": {"tier": "public"}}})
    daemon.registry.invalidate()
    outcome = asyncio.run(scheduler.fire(daemon.store.job(job["id"]), clock.now))
    assert outcome == "paused" and daemon.store.job(job["id"])["status"] == "paused"
    assert scheduler.delivery.notes and scheduler.delivery.notes[0][0] == "owner"
    assert not scheduler.delivery.posts


@needs_pi
def test_model_job_posts_its_answer_and_heartbeats_stay_quiet(instance):
    async def body(scheduler, daemon):
        job = scheduler.create(created_by="owner", guild_id="111", channel_id="c1",
                               kind="interval", spec="1h", prompt="summarize the day",
                               name="digest")
        first = await scheduler.fire(job, time.time())
        beat = scheduler.create(created_by="owner", guild_id="111", channel_id="c1",
                                kind="heartbeat", spec="1h", prompt="NOTHING_TO_REPORT")
        second = await scheduler.fire(beat, time.time())
        await daemon.backend.close_all()
        return job, first, second

    with scripted_model([]) as base_url:
        scheduler, daemon, _ = _scheduler(instance, base_url)
        # The scripted model answers "scripted run finished: <prompt>"; make the heartbeat's
        # prompt the sentinel itself so its answer counts as nothing to report.
        import scripted_model as sm

        original = sm._reply

        def reply(calls, request):
            message, reason = original(calls, request)
            if "NOTHING_TO_REPORT" in str(message.get("content")):
                message = {**message, "content": "NOTHING_TO_REPORT"}
            return message, reason

        sm._reply = reply
        try:
            job, first, second = asyncio.run(body(scheduler, daemon))
        finally:
            sm._reply = original
    assert first == "posted" and second == "quiet"
    posts = scheduler.delivery.posts
    assert len(posts) == 1 and "digest" in posts[0][2] and "summarize the day" in posts[0][2]
    run = daemon.store.runs(job["id"])[0]
    assert run["session_id"].startswith("schedule-")
    assert daemon.store.session(run["session_id"]).surface == "schedule"
