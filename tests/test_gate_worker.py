"""The gate inside a real Pi worker, driven by a scripted model (no LLM, no network).

Needs the pinned Pi (node_modules/.bin/pi, or `pi` on PATH); skipped without it.
"""

import asyncio
import os
import shutil
import sys
from pathlib import Path

import pytest
from conftest import needs_pi
from scripted_model import scripted_model, write_instance

pytestmark = needs_pi


@pytest.fixture
def instance(instance, monkeypatch):
    monkeypatch.setenv("DAGENT_TEST_SECRET_TOKEN", "must-not-reach-bash")
    return instance


def _run(home: Path, commands: list[str], exec_mode: str) -> tuple[list, Path]:
    from discord_agent import settings
    from discord_agent.backends.pi_rpc.worker import PiWorker
    from discord_agent.cli import _worker
    from discord_agent.config import paths

    calls = [("bash", {"command": c}) for c in commands]
    with scripted_model(calls) as base_url:
        write_instance(home, base_url)
        os.environ["DAGENT_TEST_MODEL_URL"] = base_url  # a loopback port the sandbox must not reach
        config, p = settings.load(home=home), paths()
        _, argv, env, sid = _worker(config, p, "private", "research", None, rpc=True,
                                    exec_override=exec_mode)

        async def ask():
            worker = PiWorker(argv, p.workspace("private"), env)
            await worker.start()
            try:
                return await worker.prompt_and_wait("run the script")
            finally:
                await worker.close()

        result = asyncio.run(ask())
    assert result.error is None, result.error
    assert len(result.tool_calls) == len(commands), result
    calls = [{"name": c.name, "result": c.result_text, "error": c.is_error} for c in result.tool_calls]
    return calls, p.scratch("private", "terminal", sid)


def test_bash_gate_without_ui(instance):
    calls, scratch = _run(instance, [
        "pwd",
        "env | grep -c -E 'TOKEN|SSH_AUTH_SOCK' || true",
        "ssh -o BatchMode=yes example.invalid true",
        "git push --dry-run",
        "cat ~/.ssh/config",
    ], "bash")
    pwd, env, ssh, push, secret = calls
    assert not pwd["error"] and pwd["result"].strip() == str(scratch)
    assert not env["error"] and env["result"].strip().splitlines()[0] == "0"
    for call in (ssh, push):
        assert call["error"] and "needs operator approval at the terminal" in call["result"]
    assert secret["error"] and "refused" in secret["result"]


SANDBOX = sys.platform == "darwin" or bool(shutil.which("bwrap") and shutil.which("socat"))


@pytest.mark.skipif(not SANDBOX, reason="no OS sandbox on this machine")
def test_bash_sandbox_contains_what_the_rules_miss(instance, tmp_path, monkeypatch):
    # A fake home, so the credential under test is a marker, not a real key.
    home = tmp_path / "fakehome"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "config").write_text("DAGENT-MARKER-SSH\n")
    monkeypatch.setenv("HOME", str(home))
    # Each command dodges the text rules on purpose; only the OS sandbox stops it.
    calls, scratch = _run(instance, [
        "pwd",
        "cat \"$(printf '%s/.%s/config' \"$HOME\" ssh)\"; echo rc=$?",
        "echo escaped > \"$HOME/escape.txt\"; echo rc=$?",
        "echo kept > note.txt && cat note.txt",
        "curl -sS -m 5 \"$DAGENT_TEST_MODEL_URL\" >/dev/null 2>&1; echo rc=$?",
        "env | grep -c -E 'TOKEN|SSH_AUTH_SOCK' || true",
    ], "bash-sandbox")
    pwd, secret, escape, note, local_net, env = calls
    assert pwd["result"].strip() == str(scratch)
    assert "DAGENT-MARKER-SSH" not in secret["result"] and "rc=0" not in secret["result"]
    assert not (home / "escape.txt").exists() and "rc=0" not in escape["result"]
    assert note["result"].strip() == "kept" and (scratch / "note.txt").exists()
    assert "rc=0" not in local_net["result"]
    assert env["result"].strip().splitlines()[0] == "0"


@pytest.mark.skipif(SANDBOX, reason="this machine has an OS sandbox")
def test_bash_sandbox_fails_closed_without_a_backend(instance):
    (call,), _ = _run(instance, ["echo should-not-run"], "bash-sandbox")
    assert call["error"] and "should-not-run" not in call["result"]
