"""Agent config, packs, exec ceilings, workspace resolution and the Pi command line."""

import pytest
from conftest import REPO, make_runtime

from discord_agent import execmode, i18n, settings
from discord_agent.agent.backend import SessionSpec
from discord_agent.backends.pi_rpc import launch
from discord_agent_tools import tiers

PACK = REPO / "tests" / "fixtures" / "pack-demo"


def demo(instance, extra: str = ""):
    (instance / "secrets").mkdir(exist_ok=True)
    (instance / "secrets" / "tool_hmac_key").write_text("k" * 48)
    return make_runtime(instance, f"packs: [{PACK}]\ntimezone: Asia/Taipei\n{extra}")


def test_core_defaults_without_instance(instance):
    config = settings.load(home=instance)
    assert config.tier_names == ["public", "team", "private"]
    assert list(config.profiles) == ["quick", "research"] and config.default_profile == "quick"
    assert tiers.names() == ("public", "team", "private")
    assert config.tier("private").file_tools and not config.tier("public").file_tools


def test_pack_layers_accumulate_and_instance_overrides(instance):
    runtime = demo(instance, "branding: {name: Mine}\nlocale: zh-TW\n")
    config = runtime.config
    assert config.branding.name == "Mine" and config.locale == "zh-TW"
    assert config.layers[1] == str(PACK)
    assert any(p.endswith("persona.md") for p in config.prompts)
    assert any(p.endswith("core/prompts/base.md") for p in config.prompts)
    team = runtime.system_append("team")
    public = runtime.system_append("public")
    assert "You are Demo" in team and "Team-only demo rule" in team
    assert "Team-only demo rule" not in public
    assert "Demo playbook" in public  # no file tools: playbooks inlined
    assert "Demo playbook" not in runtime.system_append("private")  # loaded through `read`
    assert "Opening hours" in public and "Opening hours" not in team  # static knowledge per tier
    assert runtime.denylist().hits("on secret-host-42") == ["secret-host-42"]
    assert "Surface: Discord" in runtime.surface_prompts("public", "discord")
    catalog = i18n.Catalog(config.layers)
    assert catalog.t("button.stop") == "Halt" and catalog.t("button.stop", "zh-TW") == "停止"


def test_custom_tiers_replace_the_core_ones(instance):
    runtime = make_runtime(instance, """
tiers:
  - {name: guests, max_exec: {default: none}}
  - {name: owner, file_tools: true, max_exec: {terminal: bash, default: bash-sandbox}}
""")
    assert runtime.config.tier_names == ["guests", "owner"] and tiers.top() == "owner"


@pytest.mark.parametrize(("bad", "message"), [
    ("tiers: []", "at least one tier"),
    ("default_profile: deep", "default_profile"),
    ("tiers: [{name: a, max_exec: {discord: sudo}}]", "unknown exec mode"),
    ("mcp_servers: {x: {tiers: [nobody], url: u}}", "unknown tiers"),
])
def test_invalid_configs_are_refused(instance, bad, message):
    with pytest.raises(settings.ConfigError, match=message):
        make_runtime(instance, bad)


def test_exec_ceilings_are_capped_in_code(instance):
    runtime = make_runtime(instance, """
tiers:
  - {name: public, max_exec: {default: bash}}
  - {name: private, file_tools: true, max_exec: {default: bash}}
""")
    config = runtime.config
    # The config asks for bash everywhere; code allows it only at the terminal.
    assert execmode.ceiling(config, "public", "terminal") == "bash"
    assert execmode.ceiling(config, "public", "discord") == "bash-sandbox"
    assert execmode.ceiling(config, "public", "schedule") == "run_python"
    with pytest.raises(execmode.ExecModeError):
        execmode.check_ceiling(config, "private", "discord", "bash")
    with pytest.raises(execmode.ExecModeError):
        execmode.check_ceiling(config, "private", "schedule", "bash-sandbox")
    core = settings.load(home=instance / "elsewhere")
    with pytest.raises(execmode.ExecModeError):
        execmode.check_ceiling(core, "team", "discord", "run_python")  # core team: none
    assert execmode.check_ceiling(core, "private", "discord", "bash-sandbox") == "bash-sandbox"


def spec(tier: str, mode: str = "none") -> SessionSpec:
    return SessionSpec(tier, "quick", mode, "test/model", "off")


def test_pi_argv_and_env_per_tier(instance, monkeypatch):
    monkeypatch.setenv("DEMO_METRICS_URL", "http://metrics.local/mcp")
    monkeypatch.setenv("DEMO_METRICS_TOKEN", "t0ken")
    monkeypatch.setenv("DISCORD_TOKEN", "never-in-workers")
    runtime = demo(instance)
    for tier in runtime.config.tier_names:
        runtime.render(tier)
    place = launch.Placement(surface="discord", guild_id="111", session_id="s1")
    argv = launch.pi_argv(runtime, spec("public"), rpc=True, placement=place)
    tools = argv[argv.index("--tools") + 1].split(",")
    assert "read" not in tools and "bash" not in tools and "mcp__agent__*" in tools
    assert "mcp__metrics__query_*" not in tools  # the metrics server is private-only
    assert "--skill" not in argv and argv[argv.index("-e") + 1].endswith("gate.ts")
    assert str(instance / "sessions" / "public" / "g111") in argv
    env = launch.pi_env(runtime, spec("public"), "tok", placement=place)
    assert "DISCORD_TOKEN" not in env and "DEMO_METRICS_TOKEN" not in env
    assert env["DAGENT_FILE_TOOLS"] == "0" and env["DAGENT_BASH_ALLOWED"] == "0"
    assert env["DAGENT_SCRATCH"].endswith("scratch/public/g111/s1")

    private = launch.pi_argv(runtime, spec("private", "bash-sandbox"), rpc=True, placement=place)
    tools = private[private.index("--tools") + 1].split(",")
    assert {"read", "bash", "mcp__metrics__query_*"} <= set(tools)
    assert "--skill" in private
    penv = launch.pi_env(runtime, spec("private", "bash-sandbox"), "tok", placement=place)
    assert penv["DEMO_METRICS_TOKEN"] == "t0ken" and penv["DAGENT_BASH_ALLOWED"] == "1"
    roots = penv["DAGENT_READ_ROOTS"].split(":")
    assert str(instance / "workspaces" / "private") in roots
    assert not any("sessions" in r for r in roots)  # other conversations are never readable
    denied = penv["DAGENT_DENY_PATHS"].split(":")
    assert str(instance / "sessions") in denied and str(instance / "secrets") in denied
    mcp = (instance / "workspaces" / "private" / ".pi" / "mcp.json").read_text()
    assert "metrics" in mcp and "secrets" not in mcp
    assert "memory_remove" in mcp  # daemon-only tools are hidden from workers


def test_bound_workspace_changes_bash_cwd_and_writes(instance):
    runtime = demo(instance)
    root = str(PACK / "knowledge")
    place = launch.Placement(surface="discord", guild_id="111", session_id="s1",
                             workspace_root=root, workspace_writable=True)
    env = launch.pi_env(runtime, spec("private", "bash-sandbox"), "tok", placement=place)
    assert env["DAGENT_BASH_CWD"] == root and env["DAGENT_WRITABLE_ROOTS"] == root
    assert root in env["DAGENT_READ_ROOTS"].split(":")
