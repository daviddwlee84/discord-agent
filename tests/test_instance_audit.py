import json
import os

import pytest

from discord_agent_tools import auth, instance, registry, server
from discord_agent_tools.audit import Audit


def test_home_defaults_to_xdg_state(monkeypatch, tmp_path):
    monkeypatch.delenv("DAGENT_HOME", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert instance.home() == (tmp_path / "discord-agent").resolve()
    monkeypatch.setenv("DAGENT_HOME", str(tmp_path / "x"))
    assert instance.home() == (tmp_path / "x").resolve()


def test_parse_env_handles_comments_quotes_and_export():
    values = instance.parse_env(
        "# c\n\nexport A=1\nB = 'two words'\nC=\"q\"\nnot a line\n1BAD=x\nD=a=b\n")
    assert values == {"A": "1", "B": "two words", "C": "q", "D": "a=b"}


def test_load_env_does_not_override(monkeypatch, tmp_path):
    monkeypatch.setenv("DAGENT_HOME", str(tmp_path))
    (tmp_path / "env").write_text("DAGENT_T1=from-file\nDAGENT_T2=from-file\n")
    monkeypatch.setenv("DAGENT_T1", "from-env")
    monkeypatch.delenv("DAGENT_T2", raising=False)
    assert instance.load_env() == tmp_path / "env"
    assert os.environ["DAGENT_T1"] == "from-env"
    assert os.environ["DAGENT_T2"] == "from-file"
    monkeypatch.delenv("DAGENT_T2")


def test_key_falls_back_to_instance_secrets(monkeypatch, tmp_path):
    monkeypatch.setenv("DAGENT_HOME", str(tmp_path))
    monkeypatch.delenv("DAGENT_TOOL_HMAC_KEY_FILE", raising=False)
    monkeypatch.delenv("DAGENT_TOOL_HMAC_KEY", raising=False)
    with pytest.raises(auth.TokenError):
        auth.load_key()
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "tool_hmac_key").write_text("k" * 40 + "\n")
    assert auth.load_key() == b"k" * 40


def test_audit_writes_one_masked_line_per_call(tmp_path):
    audit = Audit(tmp_path)
    audit.record(tool="account_day", tier="private", sid="s1", args={"q": "acct 99990000111122"},
                 outcome="ok", started=0.0, size=12)
    audit.record(tool="x", tier=None, sid=None, args={}, outcome="denied", started=0.0,
                 error="bad token")
    [path] = list(tmp_path.glob("tools-*.jsonl"))
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert [e["outcome"] for e in lines] == ["ok", "denied"]
    assert "99990000111122" not in lines[0]["args"] and "<id>" in lines[0]["args"]
    assert lines[1]["error"] == "bad token"
    Audit(None).record(tool="x", tier=None, sid=None, args={}, outcome="ok", started=0.0)


def test_health_reports_versions_and_tool_names_not_paths():
    tools = registry.load(["core.clock", "core.memory"])
    health = server.health(tools)
    assert health["ok"] and "clock_now" in health["tools"]
    assert "/" not in "".join(health["tools"])
