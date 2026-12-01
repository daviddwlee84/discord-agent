"""Real Pi workers against a real tools service: which tools each tier ends up with.

No model call: the gate's `/agent-tools` command reports the active tool set once the
MCP servers have connected.
"""

import asyncio
import json
import socket
import threading
import time

import pytest
from conftest import needs_pi
from scripted_model import write_instance

pytestmark = needs_pi
FILE_OR_SHELL = {"read", "bash", "edit", "write", "grep", "find", "ls", "powershell", "codemode"}


@pytest.fixture
def service(instance, monkeypatch):
    import uvicorn

    from discord_agent import settings
    from discord_agent_tools import auth, registry, server

    write_instance(instance, "http://127.0.0.1:9/v1")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setenv("DAGENT_TOOLS_URL", f"http://127.0.0.1:{port}/mcp")
    config = settings.load(home=instance)
    tools = registry.load(config.tools.plugins)
    app = server.build(auth.load_key(), port=port, tools=tools).streamable_http_app()
    uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=uv.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not uv.started and time.time() < deadline:
        time.sleep(0.05)
    yield config
    uv.should_exit = True
    thread.join(5)


def active(config, tier: str, profile: str = "quick", exec_mode: str | None = None) -> dict:
    from discord_agent.backends.pi_rpc.worker import PiWorker
    from discord_agent.cli import _worker
    from discord_agent.config import paths

    p = paths()
    _, argv, env, _ = _worker(config, p, tier, profile, None, rpc=True, exec_override=exec_mode)

    async def run():
        worker = PiWorker(argv, p.workspace(tier), env)
        await worker.start()
        try:
            return await worker.prompt_and_wait("/agent-tools")
        finally:
            await worker.close()

    result = asyncio.run(run())
    report = next(json.loads(n["message"]) for n in result.notices
                  if str(n.get("message", "")).startswith("{"))
    return report


def test_public_worker_has_only_its_tools(service):
    report = active(service, "public")
    tools = set(report["active"])
    assert tools and not tools & FILE_OR_SHELL
    assert "mcp__agent__clock_now" in tools and "mcp__agent__memory_list" in tools
    assert not {"mcp__agent__memory_remove", "mcp__agent__memory_add_as",
                "mcp__agent__memory_admin_list", "mcp__agent__run_python"} & tools
    assert report["fileTools"] is False and report["bash"] is False


def test_private_worker_gets_file_tools_and_its_exec_mode(service):
    quick = set(active(service, "private")["active"])
    assert {"read", "grep"} <= quick and not quick & {"bash", "edit", "write", "codemode"}
    sandboxed = active(service, "private", "research", "run_python")
    assert "mcp__agent__run_python" in sandboxed["active"]
    assert "bash" not in sandboxed["active"]
