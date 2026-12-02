"""`dev login`: per-tier status, provider picking and switching the tier's models."""

import json

import pytest
from scripted_model import write_instance

from discord_agent import providers
from discord_agent.cli import dev, login
from discord_agent.cli._common import effective_models, provider_gaps
from discord_agent.config import paths

CATALOG = {"openai-codex": [providers.Model("openai-codex", "big", "Big", 2.0, 8.0, 400000),
                            providers.Model("openai-codex", "small", "Small", 0.2, 1.2, 272000)],
           "anthropic": [providers.Model("anthropic", "claude-haiku-5-5", "Haiku")]}


@pytest.fixture
def home(instance, monkeypatch):
    write_instance(instance, "http://127.0.0.1:9/v1")
    (instance / "profiles.yaml").write_text(
        "defaults:\n  '*':\n    quick: {model: anthropic/claude-haiku-5-5, thinking: low}\n"
        "    research: {model: anthropic/claude-sonnet-5-5, thinking: medium}\n")
    for tier in ("public", "team", "private"):
        (instance / "agents" / tier / "models.json").unlink()
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_OAUTH_TOKEN", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(providers, "catalog", lambda repo: CATALOG)
    monkeypatch.setattr(providers, "account_providers", lambda repo, known: {"openai-codex",
                                                                              "anthropic"})
    return instance


def fake_pi(provider):
    def run(argv, env):
        (paths().agent_dir("team") / "auth.json").write_text(json.dumps({provider: {}}))
        run.argv = argv
        return 0
    return run


def answers(monkeypatch, *replies):
    queue = list(replies)
    monkeypatch.setattr("builtins.input", lambda prompt="": queue.pop(0))
    monkeypatch.setattr(login, "interactive", lambda: True)


def test_status_lists_every_tier(home, capsys):
    assert dev.Login().run() == 0
    out = capsys.readouterr().out
    assert "public" in out and "(no login)" in out and "next: discord-agent dev login public" in out


def test_guided_login_switches_the_tier(home, monkeypatch, capsys):
    pi = fake_pi("openai-codex")
    monkeypatch.setattr(login, "pi_login", pi)
    # provider by number (openai-codex is listed after the needed anthropic), account
    # sign-in, yes to switching, then a model for each profile (cheapest first: small, big)
    answers(monkeypatch, "openai-codex", "1", "y", "1", "big")
    assert dev.Login(tier="team").run() == 0
    assert pi.argv[-2:] == ["login", "openai-codex"]
    models = effective_models(*_config())["team"]
    assert models == {"quick": ("openai-codex/small", "low"),
                      "research": ("openai-codex/big", "medium")}
    assert "team" not in provider_gaps(*_config())
    assert "public" in provider_gaps(*_config())  # other tiers are untouched
    assert "quick openai-codex/small ok" in capsys.readouterr().out


def test_api_key_providers_and_invalid_model_answers(home, monkeypatch):
    pi = fake_pi("openai-codex")
    monkeypatch.setattr(login, "pi_login", pi)
    answers(monkeypatch, "2", "y", "nope", "2", "2")  # API key; a bad answer is asked again
    assert dev.Login(tier="team", provider="openai-codex").run() == 0
    assert "--api-key" in pi.argv
    assert effective_models(*_config())["team"]["quick"][0] == "openai-codex/big"


def test_without_a_terminal_a_provider_is_required(home, monkeypatch):
    monkeypatch.setattr(login, "interactive", lambda: False)
    with pytest.raises(SystemExit, match="name a provider"):
        dev.Login(tier="team").run()
    with pytest.raises(SystemExit, match="unknown tier"):
        dev.Login(tier="nope").run()


def _config():
    from discord_agent import settings

    return settings.load(home=paths().home), paths()


def test_title_model_falls_back_to_a_runnable_model(home):
    from discord_agent.daemon import Daemon

    (home / "policy.yaml").write_text("owners: ['1']\n")
    (home / "profiles.yaml").write_text(
        "defaults:\n  '*':\n    quick: {model: openai-codex/small, thinking: low}\n"
        "    research: {model: openai-codex/big}\ntitles:\n  default: anthropic/claude-haiku-5-5\n")
    (home / "agents" / "team" / "auth.json").write_text(json.dumps({"openai-codex": {}}))
    daemon = Daemon.open(*_config())
    assert daemon.title_model("team") == "openai-codex/small"
    (home / "agents" / "team" / "auth.json").write_text(json.dumps({"anthropic": {}}))
    assert daemon.title_model("team") == "anthropic/claude-haiku-5-5"


