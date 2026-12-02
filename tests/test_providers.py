"""Provider logins per tier and the plain-language turn errors."""

import json

from discord_agent import providers

PI_ERROR = ("No API key found for anthropic.\n\nUse /login to log into a provider via OAuth "
            "or API key. See:\n  /opt/app/node_modules/@earendil-works/pi-coding-agent/docs/"
            "providers.md\n  /opt/app/docs/x.md")


def test_available_reads_auth_models_and_env(tmp_path):
    (tmp_path / "auth.json").write_text(json.dumps({"openai-codex": {"type": "oauth"}}))
    (tmp_path / "models.json").write_text(json.dumps({"providers": {"local": {}}}))
    assert providers.available(tmp_path, env={}) == {"openai-codex", "local"}
    assert "anthropic" in providers.available(tmp_path, env={"ANTHROPIC_API_KEY": "k"})
    assert "acme-ai" in providers.available(tmp_path, env={"ACME_AI_API_KEY": "k"})


def test_missing_lists_unusable_models(tmp_path):
    (tmp_path / "auth.json").write_text(json.dumps({"openai-codex": {}}))
    need = providers.missing({"quick": "anthropic/claude-haiku-5-5",
                              "research": "openai-codex/gpt-6-sol"}, tmp_path, env={})
    assert need == {"anthropic": ["quick (anthropic/claude-haiku-5-5)"]}


def test_errors_get_a_remedy_and_lose_host_paths():
    assert providers.explain(PI_ERROR) == ("error.no_login", {"provider": "anthropic"})
    scrubbed = providers.scrub("boom at /opt/app/src/x.py line 3\nUse /login to fix")
    assert "/opt" not in scrubbed and "Use /login" not in scrubbed and "boom" in scrubbed
