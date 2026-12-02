"""`dev login`: sign a model provider in for one tier and point the tier's models at it.

Each tier has its own Pi directory ($DAGENT_HOME/agents/<tier>), so a public tier never
spends a private login; ~/.pi/agent is not used. OAuth logins also rotate their refresh
token, which is why a login is not copied from one directory to another.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from discord_agent import providers, settings
from discord_agent.cli._common import confirm, effective_models
from discord_agent.config import REPO, Paths

SET_BY = "cli:dev login"


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def pi_login(argv: list[str], env: dict[str, str]) -> int:
    return subprocess.call(argv, env=env)


def describe(config: settings.AgentConfig, p: Paths, tier: str) -> str:
    """One tier: its logins, and each profile's model with whether it can run."""
    have = providers.available(p.agent_dir(tier))
    models = effective_models(config, p)[tier]
    parts = []
    for profile, (model, _) in models.items():
        ok = providers.provider_of(model) in have
        parts.append(f"{profile} {model} {'ok' if ok else '(no login)'}")
    logins = ", ".join(sorted(have)) or "none"
    return f"{tier:<9} logins: {logins:<24} models: {' · '.join(parts)}"


def status(config: settings.AgentConfig, p: Paths) -> int:
    print("Each tier has its own provider login ($DAGENT_HOME/agents/<tier>); "
          "~/.pi/agent is not used.")
    for tier in config.tier_names:
        print(describe(config, p, tier))
    todo = [t for t in config.tier_names
            if any(providers.provider_of(m) not in providers.available(p.agent_dir(t))
                   for m, _ in effective_models(config, p)[t].values())]
    if todo:
        print(f"next: discord-agent dev login {todo[0]}")
    else:
        print("every tier can run its models")
    return 0


def _ask(question: str, default: str = "") -> str:
    try:
        answer = input(f"{question}{f' [{default}]' if default else ''}: ").strip()
    except EOFError:
        answer = ""
    return answer or default


def pick_provider(needed: list[str], catalog: dict, accounts: set[str]) -> str:
    """A numbered list: what the tier's models need first, then account sign-ins, then
    the common API-key providers; any other provider id can be typed."""
    order = list(dict.fromkeys([*needed, *sorted(accounts & set(providers.LABELS)),
                                *providers.LABELS, *sorted(accounts)]))
    order = [p for p in order if not catalog or p in catalog]
    print("Providers:")
    for number, provider in enumerate(order, 1):
        notes = []
        if provider in needed:
            notes.append("your models use this")
        how = providers.LABELS.get(provider) or (
            "account or API key" if provider in accounts else "API key")
        print(f"  {number:>2}) {provider:<16} {how}" + (f"  <- {', '.join(notes)}" if notes else ""))
    print("  or type another provider id (`node_modules/.bin/pi --list-models` after login)")
    answer = _ask("Provider", "1")
    if answer.isdigit() and 1 <= int(answer) <= len(order):
        return order[int(answer) - 1]
    return answer


def _price(model: providers.Model) -> str:
    if model.input is None:
        return ""
    return f"${model.input:g}/${model.output:g} per M tokens"


def pick_model(profile: str, models: list[providers.Model], current: str) -> str:
    """A numbered list (cheapest first); the current model is the default only when the
    provider offers it, since the catalog has no release dates to guess a good one."""
    refs = [m.ref for m in models]
    for number, model in enumerate(models, 1):
        context = f"{model.context // 1000}K" if model.context else ""
        print(f"  {number:>3}) {model.id:<30} {_price(model):<26} {context}")
    default = str(refs.index(current) + 1) if current in refs else ""
    while True:
        answer = _ask(f"Model for {profile} (number or id)", default)
        if answer.isdigit() and 1 <= int(answer) <= len(models):
            return refs[int(answer) - 1]
        ref = answer if "/" in answer else f"{models[0].provider}/{answer}"
        if answer and ref in refs:
            return ref
        print("  pick a number from the list")


def switch_models(config: settings.AgentConfig, p: Paths, tier: str, provider: str,
                  catalog: dict) -> None:
    """Offer to point the profiles that cannot run at the provider just signed in."""
    from discord_agent.store import Store

    have = providers.available(p.agent_dir(tier))
    stale = {profile: choice for profile, choice in effective_models(config, p)[tier].items()
             if providers.provider_of(choice[0]) not in have}
    if not stale:
        return
    names = ", ".join(stale)
    models = sorted(catalog.get(provider, []), key=lambda m: (m.input is None, m.input or 0))
    if not interactive() or not models:
        print(f"{tier}'s {names} still use providers without a login. Pick {provider} models "
              f"with `/model set` in Discord, `lazydcagent models set`, or profiles.yaml "
              f"(e.g. {provider}/{models[0].id if models else '<model-id>'}).")
        return
    if not confirm(f"Use {provider} models for {tier}'s {names}?"):
        return
    store = Store(p.state_db)
    for profile, (current, thinking) in stale.items():
        print(f"{provider} models for {profile} (cheapest first; now {current}):")
        ref = pick_model(profile, models, current)
        store.set_model_override(tier, profile, ref, thinking, SET_BY)
        print(f"  {tier}/{profile} -> {ref}")
    print("New conversations use them now; undo with `/model reset` or "
          "`lazydcagent models reset`.")


def run(cmd) -> int:
    from discord_agent.backends.pi_rpc.launch import pi_binary
    from discord_agent.cli._common import load
    from discord_agent.workspace import Runtime

    config, p = load()
    if cmd.tier is None:
        return status(config, p)
    if cmd.tier not in config.tier_names:
        raise SystemExit(f"unknown tier {cmd.tier!r}; tiers: {', '.join(config.tier_names)}")
    tier = cmd.tier
    catalog = providers.catalog(REPO)
    accounts = providers.account_providers(REPO, set(catalog))
    needed = [providers.provider_of(m) for m, _ in effective_models(config, p)[tier].values()]
    needed = [n for n in dict.fromkeys(needed)
              if n and n not in providers.available(p.agent_dir(tier))]
    print(describe(config, p, tier))
    provider = cmd.provider
    if provider is None:
        if not interactive():
            raise SystemExit(f"name a provider: discord-agent dev login {tier} <provider> "
                             f"(account sign-in: {', '.join(sorted(accounts)) or 'none'}; "
                             f"others take an API key)")
        provider = pick_provider(needed, catalog, accounts)
    api_key = cmd.api_key or provider not in accounts
    if provider in accounts and not cmd.api_key and interactive():
        api_key = _ask("Sign in with your account in the browser (1), or paste an API key (2)?",
                       "1") == "2"
    agent_dir = p.agent_dir(tier)
    agent_dir.mkdir(parents=True, exist_ok=True)
    argv = [pi_binary(Runtime.load(config, p, load_tools=False)), "auth", "login", provider]
    argv += ["--api-key"] if api_key else []
    argv += ["--no-browser"] if cmd.no_browser and not api_key else []
    print(f"Signing {provider} in for tier {tier} (stored in {agent_dir}).")
    code = pi_login(argv, {**os.environ, "PI_CODING_AGENT_DIR": str(agent_dir)})
    if code != 0:
        print(f"login did not finish (pi exited {code})", file=sys.stderr)
        return code
    if provider not in providers.available(agent_dir):
        print(f"warning: no {provider} login found in {Path(agent_dir) / 'auth.json'}",
              file=sys.stderr)
        return 1
    switch_models(config, p, tier, provider, catalog)
    print(describe(config, p, tier))
    return 0
