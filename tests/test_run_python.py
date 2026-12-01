import sys
from pathlib import Path

import pytest

from discord_agent_tools import auth, registry, sandbox_run
from discord_agent_tools.server import Gate, tool_tiers

KEY = b"k" * 40
LOCAL = [sys.executable, "-I", "-B", "-"]  # the script runner without systemd (tests only)


def test_exec_claim_roundtrip_and_default():
    claims = auth.verify(KEY, auth.mint(KEY, "private", "s1", now=1000, exec_mode="run_python"),
                         now=1001)
    assert claims.exec == "run_python"
    assert auth.verify(KEY, auth.mint(KEY, "private", "s1", now=1000), now=1001).exec == "none"
    with pytest.raises(ValueError):
        auth.mint(KEY, "private", "s1", exec_mode="root")


class _Request:
    def __init__(self, token):
        self.headers = {"authorization": f"Bearer {token}"}


class _Context:
    def __init__(self, token):
        self.request_context = type("RC", (), {"request": _Request(token)})()


def test_run_python_needs_the_exec_claim():
    tools = registry.load(["core.run_python", "core.memory"])
    gate = Gate(KEY, tools, tool_tiers(tools))
    allowed = auth.mint(KEY, "private", "s", exec_mode="run_python")
    assert gate.check(f"Bearer {allowed}", "run_python").exec == "run_python"
    for token in (auth.mint(KEY, "private", "s"),                       # exec none
                  auth.mint(KEY, "private", "s", exec_mode="bash-sandbox")):
        with pytest.raises(auth.TokenError):
            gate.check(f"Bearer {token}", "run_python")
    worker = auth.mint(KEY, "team", "s")
    with pytest.raises(auth.TokenError, match="daemon"):
        gate.check(f"Bearer {worker}", "memory_remove")


def test_tools_policy_cannot_widen_run_python(tmp_path, monkeypatch):
    policy = tmp_path / "tools-policy.yaml"
    policy.write_text("allow:\n  run_python: [team]\n  memory_add: [private]\n")
    monkeypatch.setenv("DAGENT_TOOLS_POLICY", str(policy))
    tools = registry.load(["core.run_python", "core.memory"])
    table = tool_tiers(tools)
    assert table["memory_add"] == {"private"}  # ordinary tools can be narrowed or widened
    assert table["run_python"] == {"public", "team", "private"}  # exec tools ignore the file


def test_unit_argv_sandboxes_the_script(tmp_path):
    hidden = sandbox_run.hidden_paths(Path("/home/u"), Path("/home/u/.local/state/discord-agent"))
    argv = sandbox_run.unit_argv("dagent-run-x", 60, "/venv/bin/python", hidden,
                                 sandbox_run.script_env("/data/root"))
    assert argv[:5] == ["systemd-run", "--user", "--pipe", "--wait", "--collect"]
    props = {argv[i + 1] for i, a in enumerate(argv) if a == "-p"}
    for prop in ("PrivateNetwork=yes", "PrivateUsers=yes", "ProtectSystem=strict",
                 "ProtectHome=read-only", "PrivateTmp=yes", "NoNewPrivileges=yes",
                 "RuntimeMaxSec=60", "MemoryMax=2G", "TasksMax=64"):
        assert prop in props
    assert "InaccessiblePaths=-/home/u/.ssh" in props
    assert "InaccessiblePaths=-/home/u/.local/state/discord-agent/secrets" in props
    assert "--setenv=DAGENT_RUN_PYTHON_DATA=/data/root" in argv
    assert argv[-5:] == ["--", "/venv/bin/python", "-I", "-B", "-"]


def test_parse_status_reads_systemd_result():
    status = sandbox_run.parse_status([
        "Running as unit: dagent-run-x.service",
        "Finished with result: oom-kill",
        "Main processes terminated with: code=killed/status=KILL",
        "Memory peak: 2.0G",
    ])
    assert status == {"result": "oom-kill", "terminated": "code=killed/status=KILL",
                      "memory_peak": "2.0G"}


def test_run_captures_output_and_exit_code():
    result = sandbox_run.run("import sys\nprint('hello')\nprint('oops', file=sys.stderr)\nsys.exit(3)",
                             argv_override=LOCAL)
    assert result["stdout"] == "hello\n" and result["stderr"] == "oops"
    assert result["exit_code"] == 3 and result["result"] == "exit-code"
    assert not result["truncated"]


def test_run_caps_output():
    result = sandbox_run.run("print('x' * 100_000)", argv_override=LOCAL)
    assert len(result["stdout"]) == sandbox_run.OUTPUT_LIMIT and result["truncated"]
    assert result["output_bytes"] > 100_000


def test_run_stops_at_the_time_limit():
    result = sandbox_run.run("import time\ntime.sleep(30)", timeout_s=1, argv_override=LOCAL,
                             grace_s=0.5)
    assert result["result"] == "timeout" and result["seconds"] < 10


def test_run_rejects_bad_scripts():
    with pytest.raises(sandbox_run.RunError):
        sandbox_run.run("   ", argv_override=LOCAL)
    with pytest.raises(sandbox_run.RunError):
        sandbox_run.run("x" * (sandbox_run.MAX_CODE_BYTES + 1), argv_override=LOCAL)


@pytest.mark.skipif(sandbox_run.available(), reason="this host can run the sandbox")
def test_run_reports_unavailable_without_systemd():
    with pytest.raises(sandbox_run.RunError, match="systemd user manager"):
        sandbox_run.run("print(1)")
