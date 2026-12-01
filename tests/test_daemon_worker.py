"""The daemon core with a real Pi worker and a scripted model (no Discord, no LLM)."""

import asyncio
import json

import pytest
from conftest import needs_pi
from scripted_model import scripted_model, write_instance

from discord_agent.execmode import ExecModeError

POLICY = """
owners: [owner]
guild_defaults: {max_tier: team, default_tier: team, limits: {daily_prompts: 2}}
"""


def _open(home, base_url, policy=POLICY):
    from discord_agent import settings
    from discord_agent.config import paths
    from discord_agent.daemon import Daemon

    write_instance(home, base_url)
    (home / "policy.yaml").write_text(policy)
    return Daemon.open(settings.load(home=home), paths())


class Recorder:
    def __init__(self):
        self.events = []
        self.done = asyncio.Event()

    async def on_event(self, event):
        self.events.append(event)
        if event.kind == "done":
            self.done.set()


def test_daemon_refuses_without_an_instance_policy(instance):
    from discord_agent import settings
    from discord_agent.config import paths
    from discord_agent.daemon import Daemon

    with pytest.raises(SystemExit, match="no instance policy"):
        Daemon.open(settings.load(home=instance), paths())


def test_specs_follow_ceilings_overrides_and_guild_models(instance):
    daemon = _open(instance, "http://127.0.0.1:9/v1")
    team = daemon.new_session(tier="team", profile="research", guild_id="111", channel_id="ct",
                              created_by="u", title="q")
    spec = daemon.spec_for(team)
    assert (spec.tier, spec.exec_mode, spec.model) == ("team", "none", "dagent-test/scripted")
    daemon.store.upsert_guild("111", status="active")
    daemon.store.set_guild_config("111", {"models": {"research": {"model": "guild/model"}}})
    daemon.registry.invalidate()
    assert daemon.spec_for(team).model == "guild/model"
    daemon.store.set_model_override("team", "research", "other/model", "high", "admin")
    assert daemon.spec_for(team).model == "other/model"  # an owner override wins
    # Unsandboxed bash is terminal-only: a Discord worker configured with it refuses to start.
    profiles = instance / "profiles.yaml"
    profiles.write_text(profiles.read_text().replace(
        "research: {model: dagent-test/scripted, thinking: off}",
        "research: {model: dagent-test/scripted, thinking: off, exec: bash}"))
    from discord_agent.profiles import Profiles

    daemon.profiles = Profiles.load(profiles, ["quick", "research"])
    private = daemon.new_session(tier="private", profile="research", guild_id=None,
                                 channel_id="dm", created_by="u", title="q")
    with pytest.raises(ExecModeError):
        daemon.spec_for(private)
    argv = asyncio.run(daemon.make_worker(team.id, spec)).argv  # memory unreachable: no notes
    note = argv[argv.index("--append-system-prompt") + 1]
    assert "Surface: Discord" in note and "Code execution: none" in note
    assert str(instance / "sessions" / "team" / "g111") in argv


def test_quotas(instance):
    from discord_agent.daemon import QuotaExceeded

    daemon = _open(instance, "http://127.0.0.1:9/v1")
    daemon.store.upsert_guild("111", status="active")
    place = daemon.place("111", "c1")
    for sid in ("a", "b"):
        daemon.store.add_usage(guild_id="111", session_id=sid, user_id="u", cost=0.1)
    with pytest.raises(QuotaExceeded) as refused:
        daemon.check_quota(place, "team", "u")
    assert refused.value.key == "router.quota_prompts"
    daemon.check_quota(place, "team", "owner")  # owners are exempt
    daemon.check_quota(daemon.place("222", "c1"), "team", "u")  # other servers are not affected


@needs_pi
def test_prompt_runs_a_turn_logs_it_and_records_usage(instance):
    async def body(daemon):
        session = daemon.new_session(tier="team", profile="quick", guild_id="111",
                                     channel_id="ct", created_by="u", title="q")
        sink = Recorder()
        try:
            await daemon.prompt(session, "[u]: hello there", sink, user_id="u")
            await asyncio.wait_for(sink.done.wait(), 60)
        finally:
            await daemon.backend.close_all()
        return sink

    with scripted_model([]) as base_url:
        daemon = _open(instance, base_url)
        sink = asyncio.run(body(daemon))
    kinds = [e.kind for e in sink.events]
    assert kinds[0] == "accepted" and kinds[-2:] == ["answer", "done"] and "usage" in kinds
    assert sink.events[-2].text.endswith("hello there")
    lines = [json.loads(line) for f in (instance / "audit").glob("chat-*.jsonl")
             for line in f.read_text().splitlines()]
    assert [e["kind"] for e in lines] == ["session", "turn"]
    assert lines[1]["outcome"] == "answered"
    used = daemon.store.usage_report(since=0, group_by="guild")
    assert used[0]["key"] == "111" and used[0]["calls"] >= 1
    topics = [e["topic"] for e in daemon.store.events_after(0)]
    assert {"sessions", "workers", "usage"} <= set(topics)


@needs_pi
def test_fork_copies_history_into_a_new_session(instance):
    async def body(daemon):
        source = daemon.new_session(tier="team", profile="quick", guild_id="111",
                                    channel_id="ct", created_by="u", title="q")
        first = Recorder()
        await daemon.prompt(source, "remember pineapple", first)
        await asyncio.wait_for(first.done.wait(), 60)
        fork = daemon.new_session(tier="team", profile="quick", guild_id="111", channel_id="ct",
                                  created_by="u", title="btw", forked_from=source.id)
        second = Recorder()
        await daemon.prompt(fork, "and now?", second)
        await asyncio.wait_for(second.done.wait(), 60)
        worker = daemon.backend.get(fork.id)
        messages = await worker.worker.request({"type": "get_messages"})
        await daemon.backend.close_all()
        return messages["data"]["messages"]

    with scripted_model([]) as base_url:
        daemon = _open(instance, base_url)
        messages = asyncio.run(body(daemon))
    texts = json.dumps(messages)
    assert "remember pineapple" in texts and "and now?" in texts


def test_bot_registers_commands_and_buttons(instance):
    from discord_agent.gateway import components
    from discord_agent.gateway.bot import PERMISSIONS, AgentBot, invite_url

    daemon = _open(instance, "http://127.0.0.1:9/v1")
    bot = AgentBot(daemon)
    names = {c.name for c in bot.tree.get_commands()}
    assert {"new", "ask", "stop", "queue", "clear-queue", "btw", "fork", "compact", "profile",
            "context", "session", "resume", "archive", "status", "memory", "remind", "agent",
            "model", "schedule"} <= names
    assert components.StopButton("discord-abc").item.custom_id == "dagent:stop:discord-abc"
    assert components.ThreadButton("discord-abc").item.custom_id == "dagent:thread:discord-abc"
    assert not PERMISSIONS.administrator and not PERMISSIONS.mention_everyone
    assert not PERMISSIONS.manage_messages and PERMISSIONS.create_public_threads
    url = invite_url(123)
    assert "client_id=123" in url and "applications.commands" in url


def test_daemon_discord_tools_register(instance):
    """The daemon's worker endpoint builds with read, draft and schedule tools."""
    from discord_agent.discord_read import DiscordReader, build_http
    from discord_agent.gateway.bot import AgentBot

    daemon = _open(instance, "http://127.0.0.1:9/v1")
    bot = AgentBot(daemon)
    mcp = build_http(DiscordReader(lambda: None, lambda: daemon.policy, daemon.place),
                     b"k" * 40, "127.0.0.1", 0)
    bot._register_worker_tools(mcp)
    names = {t.name for t in asyncio.run(mcp.list_tools())}
    assert names == {"discord_search", "discord_history", "discord_channels", "discord_draft",
                     "schedule_propose", "schedule_list"}
