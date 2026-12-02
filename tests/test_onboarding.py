"""set-secret guidance and the shape check for pasted secrets (no network)."""

from __future__ import annotations

import base64
import io
import sys

import pytest

from discord_agent import cli, onboarding

APP_ID = "123456789012345678"
SEGMENT = base64.urlsafe_b64encode(APP_ID.encode()).decode().rstrip("=")
TOKEN = f"{SEGMENT}.GAbCdE.{'x' * 38}"
NOT_AN_ID = base64.urlsafe_b64encode(b"not-a-discord-id-at-all").decode().rstrip("=")


def test_valid_token_yields_application_id():
    result = onboarding.check_discord_token(f"  Bot {TOKEN}\n")
    assert result.problem is None
    assert result.value == TOKEN
    assert result.application_id == APP_ID


@pytest.mark.parametrize(("raw", "hint"), [
    (APP_ID, "numeric id"),
    ("a" * 64, "Public Key"),
    ("AbCdEfGhIjKlMnOpQrStUvWxYz012345", "Client Secret"),
    ("hello world", "three dot-separated"),
    (f"{NOT_AN_ID}.GAbCdE.{'x' * 38}", "Discord id"),
])
def test_wrong_values_are_named(raw, hint):
    assert hint in onboarding.check_discord_token(raw).problem


def test_generated_secrets_reject_short_values():
    assert onboarding.check("admin_token", "short").problem
    assert onboarding.check("admin_token", "x" * 40).problem is None


def run_set_secret(monkeypatch, home, stdin, *argv):
    monkeypatch.setenv("DAGENT_HOME", str(home))
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    return cli.main(["set-secret", *argv])


def test_set_secret_stores_and_prints_next_steps(monkeypatch, tmp_path, capsys):
    assert run_set_secret(monkeypatch, tmp_path, TOKEN + "\n", "discord_token") == 0
    assert (tmp_path / "secrets" / "discord_token").read_text() == TOKEN + "\n"
    out = capsys.readouterr().out
    assert f"/applications/{APP_ID}/bot" in out
    assert "discord-check --fix" in out


def test_set_secret_refuses_suspicious_value_without_force(monkeypatch, tmp_path, capsys):
    assert run_set_secret(monkeypatch, tmp_path, "a" * 64, "discord_token") == 1
    assert not (tmp_path / "secrets" / "discord_token").exists()
    assert "--force" in capsys.readouterr().err
    assert run_set_secret(monkeypatch, tmp_path, "a" * 64, "discord_token", "--force") == 0
    assert (tmp_path / "secrets" / "discord_token").exists()
