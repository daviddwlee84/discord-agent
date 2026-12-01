"""Shared fixtures: an isolated instance directory and a worker factory."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
sys.path.insert(0, str(TESTS))
HAS_PI = (REPO / "node_modules" / ".bin" / "pi").exists() or shutil.which("pi") is not None
needs_pi = pytest.mark.skipif(not HAS_PI, reason="Pi is not installed")

CLEARED_ENV = ("DAGENT_PROFILES", "DAGENT_POLICY", "DAGENT_TOOL_HMAC_KEY",
               "DAGENT_TOOL_HMAC_KEY_FILE", "DAGENT_HTTP_PROXY", "HTTP_PROXY", "HTTPS_PROXY",
               "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy", "DAGENT_AGENT_CONFIG",
               "DAGENT_TIERS", "DAGENT_TOOLS_POLICY", "DAGENT_AUDIT_DIR", "DAGENT_MEMORY_DIR",
               "DAGENT_TIMEZONE", "DAGENT_ADMIN_SOCKET")


@pytest.fixture(autouse=True)
def _tiers_reset(monkeypatch):
    """Each test starts with the default tier order and no configured instance."""
    from discord_agent_tools import tiers

    for key in CLEARED_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(tiers, "_configured", None)
    yield


@pytest.fixture
def instance(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("DAGENT_HOME", str(home))
    monkeypatch.setenv("DAGENT_TOOLS_URL", "http://127.0.0.1:9/mcp")
    monkeypatch.setenv("DAGENT_DISCORD_MCP_URL", "http://127.0.0.1:9/mcp")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    return home


def make_runtime(home: Path, agent_yaml: str | None = None):
    from discord_agent import settings
    from discord_agent.config import Paths
    from discord_agent.workspace import Runtime

    path = None
    if agent_yaml is not None:
        path = home / "agent.yaml"
        path.write_text(agent_yaml)
    config = settings.load(path, home=home)
    return Runtime.load(config, Paths(repo=REPO, home=home))


def worker_factory(runtime, surface: str = "terminal", guild_id: str | None = None):
    """A pool factory building real Pi workers from the runtime (no daemon)."""
    from discord_agent.backends.pi_rpc import launch
    from discord_agent.backends.pi_rpc.worker import PiWorker
    from discord_agent_tools import auth

    def make(session_id, spec, ctx=None):
        runtime.render(spec.tier)
        placement = launch.Placement(surface=surface, guild_id=guild_id, session_id=session_id)
        token = auth.mint(auth.load_key(), spec.tier, session_id, exec_mode=spec.exec_mode,
                          scope={"surface": surface, "guild": guild_id})
        argv = launch.pi_argv(runtime, spec, rpc=True, placement=placement)
        env = launch.pi_env(runtime, spec, token, placement=placement)
        return PiWorker(argv, runtime.paths.workspace(spec.tier), env)
    return make
