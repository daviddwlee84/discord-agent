"""Owner policy, server registry and clamps, thread-first routing, and the store."""

import time

import pytest

from discord_agent import guilds
from discord_agent.daemon import GuildRegistry
from discord_agent.policy import Policy, PolicyError, audience_tier, may_post
from discord_agent.router import Incoming, route, upgrade
from discord_agent.store import Store

POLICY = {
    "owners": ["owner"],
    "onboarding": {"mode": "allowlist", "allow": ["g-auto"], "deny": ["g-bad"],
                   "max_tier": "public"},
    "guild_defaults": {"max_tier": "team", "default_tier": "public",
                       "limits": {"per_user_per_hour": 30, "daily_prompts": 200},
                       "scheduler": {"min_interval_s": 900}},
    "allowed_models": {"public": ["cheap/model"], "team": ["cheap/model", "good/model"]},
    "dm": {"default_tier": None, "users": {"owner": "private"}},
    "guilds": {"g-file": {"max_tier": "private", "default_tier": "team", "mode": "mention",
                          "channels": {"c-priv": {"tier": "private"}}}},
}


@pytest.fixture
def registry(tmp_path):
    store = Store(tmp_path / "state.db")
    policy = Policy.from_dict(POLICY)
    return GuildRegistry(store, lambda: policy), policy, store


def test_policy_validation():
    with pytest.raises(PolicyError, match="unknown tier"):
        Policy.from_dict({"dm": {"users": {"u": "root"}}})
    with pytest.raises(ValueError):
        Policy.from_dict({"guilds": {"g": {"mode": "loud"}}})


def test_onboarding_and_effective_config(registry):
    reg, policy, store = registry
    assert reg.joined("g-new", "New") == "pending"
    assert reg.place("g-new", "c1").status == "pending"
    assert audience_tier(reg.place("g-new", "c1")) is None  # silent until registered
    assert reg.joined("g-auto", "Auto") == "active"
    assert audience_tier(reg.place("g-auto", "c1")) == "public"
    assert reg.joined("g-bad", "Bad") == "blocked"
    assert reg.resolve("g-file")[0] == "active"  # file-managed servers need no registration
    file_place = reg.place("g-file", "c1")
    assert audience_tier(file_place) == "team"
    assert audience_tier(reg.place("g-file", "c-priv")) == "private"
    # A runtime overlay is clamped to the owner's ceilings.
    store.upsert_guild("g-new", status="active", max_tier="team")
    store.set_guild_config("g-new", {"default_tier": "private", "limits": {"daily_prompts": 999},
                                     "models": {"quick": {"model": "fancy/model"}},
                                     "scheduler": {"min_interval_s": 60},
                                     "channels": {"c9": {"tier": "private"}}})
    reg.invalidate("g-new")
    status, config, warnings = reg.resolve("g-new")
    assert status == "active" and config.default_tier == "team"
    assert config.channels["c9"].tier == "team" and config.limits.daily_prompts == 200
    assert "quick" not in config.models and config.scheduler.min_interval_s == 900
    assert len(warnings) == 5
    # Rejoining keeps an earlier decision.
    assert reg.joined("g-new", "New") == "active"


def test_dm_places(registry):
    reg, _, _ = registry
    assert audience_tier(reg.place(None, "dm1", user_id="owner")) == "private"
    assert audience_tier(reg.place(None, "dm2", user_id="stranger")) is None


def place(reg, guild, channel, parent=None, user="u1"):
    return reg.place(guild, channel, parent, user)


def decide(reg, policy, event):
    return route(policy, event, default_profile="quick",
                 invoke_default={"public": "everyone", "team": "everyone", "private": "admins"},
                 require_hidden={"private"})


def test_thread_first_routing(registry):
    reg, policy, store = registry
    reg.joined("g-auto", "Auto")
    p = place(reg, "g-auto", "c1")
    # Thread mode (default): any message in the channel opens a thread session.
    r = decide(reg, policy, Incoming("message", "u1", p))
    assert r.action == "prompt" and r.new_thread and r.tier == "public" and r.profile == "quick"
    # An unbound thread is ignored unless the bot is named; then it is bound.
    t = place(reg, "g-auto", "t1", parent="c1")
    assert decide(reg, policy, Incoming("message", "u1", t, in_thread=True)).action == "ignore"
    bound = decide(reg, policy, Incoming("message", "u1", t, in_thread=True, mentions_bot=True))
    assert bound.bind_thread and not bound.new_thread
    # A bound thread continues its session without a mention.
    session = store.create_session("s1", tier="public", profile="research", surface="discord",
                                   guild_id="g-auto", channel_id="c1", thread_id="t1")
    cont = decide(reg, policy, Incoming("message", "u1", t, in_thread=True, thread_session=session))
    assert cont.session == session and cont.profile == "research"
    # /new opens a thread with the requested profile; /ask answers in place.
    new = decide(reg, policy, Incoming("new", "u1", p, profile="research"))
    assert new.new_thread and new.profile == "research"
    ask = decide(reg, policy, Incoming("ask", "u1", p))
    assert not ask.new_thread and ask.offer_thread


def test_mention_mode_tiers_and_permissions(registry):
    reg, policy, store = registry
    p = place(reg, "g-file", "c1")  # mention mode, team tier
    assert decide(reg, policy, Incoming("message", "u1", p)).action == "ignore"
    mentioned = decide(reg, policy, Incoming("message", "u1", p, mentions_bot=True))
    assert mentioned.action == "prompt" and mentioned.offer_thread and not mentioned.new_thread
    # A private channel answers admins only (invoke_default) and must be hidden.
    priv = place(reg, "g-file", "c-priv")
    refused = decide(reg, policy, Incoming("message", "u1", priv, mentions_bot=True))
    assert refused.action == "refuse" and refused.reason == "router.not_allowed"
    hidden = decide(reg, policy, Incoming("message", "owner", priv, mentions_bot=True,
                                          everyone_can_read=True))
    assert hidden.reason == "router.hidden_required"
    ok = decide(reg, policy, Incoming("message", "owner", priv, mentions_bot=True))
    assert ok.action == "prompt" and ok.tier == "private"
    # A private session never continues in a team place.
    secret = store.create_session("s2", tier="private", profile="quick", surface="discord",
                                  guild_id="g-file", channel_id="c-priv")
    leak = decide(reg, policy, Incoming("message", "owner", p, reply_session=secret))
    assert leak.reason == "router.more_private"
    assert may_post("team", "private") and not may_post("private", "team")
    assert upgrade(policy, secret, p, "owner") == "router.cannot_thread"


def test_blocked_roles_and_allow_lists(registry):
    reg, policy, store = registry
    store.upsert_guild("g-x", status="active", max_tier="team")
    store.set_guild_config("g-x", {"blocked_roles": ["no-agent"], "allow_roles": ["r-ok"],
                                   "admins": {"users": ["boss"]}})
    reg.invalidate()
    p = place(reg, "g-x", "c1")
    blocked = decide(reg, policy, Incoming("message", "u1", p, role_ids=["r-ok"],
                                           role_names=["No-Agent"], mentions_bot=True))
    assert blocked.reason == "router.blocked_role"
    assert decide(reg, policy, Incoming("message", "u1", p, role_ids=["r-ok"])).action == "prompt"
    assert decide(reg, policy, Incoming("message", "u2", p, mentions_bot=True)).action == "refuse"
    assert decide(reg, policy, Incoming("message", "boss", p)).action == "prompt"  # server admin


def test_pending_server_commands_explain(registry):
    reg, policy, _ = registry
    reg.joined("g-new", "New")
    p = place(reg, "g-new", "c1")
    assert decide(reg, policy, Incoming("message", "u1", p, mentions_bot=True)).action == "ignore"
    assert decide(reg, policy, Incoming("new", "u1", p)).reason == "router.not_registered"


def test_store_migrations_sessions_jobs_usage(tmp_path):
    store = Store(tmp_path / "state.db")
    assert store.schema_version == 2
    store.create_session("s1", tier="team", profile="quick", surface="discord", guild_id="g1",
                         channel_id="c1", thread_id="t1", workspace="repo", forked_from="s0")
    row = store.session_for_thread("t1")
    assert row.workspace == "repo" and row.forked_from == "s0" and row.status == "active"
    store.move_thread("s1", "t2")
    assert store.session_for_thread("t1") is None and store.session_for_thread("t2").id == "s1"
    store.add_usage(guild_id="g1", session_id="s1", user_id="u", tier="team", model="m",
                    input=10, output=5, cost=0.25)
    store.add_usage(guild_id="g2", session_id="s9", user_id="u", tier="team", model="m",
                    input=1, output=1, cost=1.0)
    assert store.usage_since(time.time() - 60, guild_id="g1")["cost"] == pytest.approx(0.25)
    report = store.usage_report(since=0, group_by="guild")
    assert [r["key"] for r in report] == ["g2", "g1"]
    store.upsert_guild("g1", name="One", status="active")
    version = store.set_guild_config("g1", {"default_tier": "public"})
    assert store.set_guild_config("g1", {}, expect_version=version - 1) == -1
    seq = store.add_event("jobs", "created", {"x": 1}, "g1")
    assert store.events_after(seq - 1)[0]["data"] == {"x": 1}
    reopened = Store(tmp_path / "state.db")  # migrations are idempotent
    assert reopened.schema_version == 2 and reopened.session("s1") is not None


def test_guild_effective_clamp_defaults():
    config, warnings = guilds.effective({}, None, {"default_tier": "private"}, max_tier="public")
    assert config.default_tier == "public" and warnings


def test_unquoted_discord_ids_are_strings():
    policy = Policy.from_dict({"owners": [123456789012345678],
                               "guilds": {987654321098765432: {"channels": {111: {"tier": "team"}},
                                                               "admins": {"users": [5]}}}})
    assert policy.is_owner("123456789012345678")
    entry = policy.file_guild("987654321098765432")
    config = guilds.GuildConfig.model_validate(entry)
    assert "111" in config.channels and config.admins.users == ["5"]


def test_application_owners_apply_only_while_policy_lists_none():
    empty = Policy.from_dict({})
    assert empty.owners_source == "none" and not empty.is_owner("42")
    empty.app_owners = frozenset({"42"})
    assert empty.owners_source == "application"
    assert empty.is_owner("42") and empty.operator() == "42"
    explicit = Policy.from_dict({"owners": ["7"]})
    explicit.app_owners = frozenset({"42"})
    assert explicit.owners_source == "policy"
    assert explicit.is_owner("7") and not explicit.is_owner("42")
