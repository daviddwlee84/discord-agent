"""Helpers shared by the commands: instance loading, secrets, provider checks."""

from __future__ import annotations

import os
from pathlib import Path

from discord_agent import settings
from discord_agent.config import Paths, paths
from discord_agent_tools import instance

SECRETS = ("discord_token", "tool_hmac_key", "admin_token")
TOKEN_REJECTED = ("the Discord token was rejected. Reset it on the Bot page of "
                  "https://discord.com/developers/applications and store the new one with "
                  "`discord-agent set-secret discord_token`")


def load(home: Path | None = None) -> tuple[settings.AgentConfig, Paths]:
    instance.load_env()
    p = paths()
    try:
        config = settings.load(home=p.home)
    except settings.ConfigError as error:
        raise SystemExit(f"agent config: {error}") from error
    return config, p


def write_secret(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(value.strip() + "\n")


def confirm(question: str) -> bool:
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def discord_token() -> str:
    explicit = os.environ.get("DISCORD_TOKEN")
    if explicit:
        return explicit
    path = paths().secret("discord_token")
    if not path.is_file():
        raise SystemExit("no Discord token: run `discord-agent set-secret discord_token` "
                         "(it explains where to find the token)")
    return path.read_text().strip()


def effective_models(config: settings.AgentConfig, p: Paths) -> dict[str, dict[str, tuple]]:
    """{tier: {profile: (model, thinking)}} as new workers get them: profiles.yaml, then
    runtime overrides (`/model set`, `lazydcagent models set`, `dev login`)."""
    from discord_agent.profiles import Profiles
    from discord_agent.store import Store

    profiles = Profiles.load(p.profiles_file, list(config.profiles))
    store = Store(p.state_db)
    result: dict[str, dict[str, tuple]] = {}
    for tier in config.tier_names:
        result[tier] = {}
        for profile in config.profiles:
            override = store.model_override(tier, profile)
            choice = profiles.resolve(tier, profile)
            result[tier][profile] = override or (choice.model, choice.thinking)
    return result


def provider_gaps(config: settings.AgentConfig, p: Paths) -> dict[str, dict[str, list[str]]]:
    """{tier: {provider: [profiles using it]}} for models a tier has no login for."""
    from discord_agent import providers

    gaps = {}
    for tier, models in effective_models(config, p).items():
        need = providers.missing({profile: m[0] for profile, m in models.items()},
                                 p.agent_dir(tier))
        if need:
            gaps[tier] = need
    return gaps


def provider_hint(tier: str, provider: str, uses: list[str]) -> str:
    return (f"tier {tier} uses {provider} ({', '.join(uses)}) but has no login for it; "
            f"`discord-agent dev login {tier}` signs a provider in and switches the models")


def check(ok: bool, label: str, detail: str = "") -> bool:
    print(f"{'ok ' if ok else 'ERR'} {label}{': ' + detail if detail else ''}")
    return ok


def image(value: str | None) -> bytes | None:
    """An image flag: a file path, or `none` to remove the image."""
    if value is None or value.lower() == "none":
        return None
    path = Path(value).expanduser()
    if not path.is_file():
        raise SystemExit(f"no such image: {path}")
    return path.read_bytes()

