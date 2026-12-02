"""Which model providers each tier can use, and plain-language turn errors.

Every tier has its own Pi agent directory (``agents/<tier>``) so a public tier never
spends a private login. A login there is ``auth.json`` (``dev login``), a provider in
``models.json``, or the provider's API key in the environment.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

# Environment variables Pi reads for the common providers; others use <PROVIDER>_API_KEY.
ENV_KEYS = {
    "anthropic": ("ANTHROPIC_API_KEY", "ANTHROPIC_OAUTH_TOKEN"),
    "openai": ("OPENAI_API_KEY",),
    "google": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "openrouter": ("OPENROUTER_API_KEY",),
    "xai": ("XAI_API_KEY",),
    "groq": ("GROQ_API_KEY",),
    "mistral": ("MISTRAL_API_KEY",),
    "deepseek": ("DEEPSEEK_API_KEY",),
}


# How each common provider signs in, shown when picking one.
LABELS = {
    "anthropic": "Claude: Pro/Max subscription (account) or API key",
    "openai-codex": "ChatGPT Plus/Pro subscription (Codex)",
    "github-copilot": "GitHub Copilot subscription",
    "openai": "OpenAI API key",
    "google": "Google Gemini API key",
    "openrouter": "OpenRouter: account or API key, many models",
    "xai": "xAI (Grok): account or API key",
    "deepseek": "DeepSeek API key",
    "mistral": "Mistral API key",
    "groq": "Groq API key",
}
PI_AI = Path("node_modules") / "@earendil-works" / "pi-ai" / "dist"
_OAUTH_HELPERS = {"callback-server", "device-code", "load", "pkce", "trusted-url"}
_CATALOG_JS = ("import(process.argv[1]).then(m => { const out = {};"
               " for (const [p, ms] of Object.entries(m.MODELS)) out[p] = Object.values(ms).map("
               "x => ({id: x.id, name: x.name, input: x.cost ? x.cost.input : null,"
               " output: x.cost ? x.cost.output : null, context: x.contextWindow || null}));"
               " process.stdout.write(JSON.stringify(out)); })")


@dataclass(frozen=True)
class Model:
    provider: str
    id: str
    name: str
    input: float | None = None    # USD per million input tokens
    output: float | None = None
    context: int | None = None

    @property
    def ref(self) -> str:
        return f"{self.provider}/{self.id}"


def catalog(repo: Path) -> dict[str, list[Model]]:
    """Pi's built-in model catalog by provider (empty when Pi is not installed)."""
    module = repo / PI_AI / "models.generated.js"
    if not module.is_file():
        return {}
    try:
        out = subprocess.run(["node", "-e", _CATALOG_JS, module.as_uri()], capture_output=True,
                             text=True, timeout=30, check=True).stdout
        raw = json.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    return {provider: [Model(provider, m["id"], m.get("name") or m["id"], m.get("input"),
                             m.get("output"), m.get("context")) for m in models]
            for provider, models in raw.items()}


def account_providers(repo: Path, known: set[str]) -> set[str]:
    """Providers Pi can sign in to with an account (OAuth), not only an API key."""
    folder = repo / PI_AI / "auth" / "oauth"
    names = {f.stem for f in folder.glob("*.js")} - _OAUTH_HELPERS if folder.is_dir() else set()
    return names & known if known else names


def provider_of(model: str) -> str | None:
    return model.split("/", 1)[0] if "/" in model else None


def _keys(path: Path, field: str | None = None) -> set[str]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return set()
    if field:
        data = data.get(field) or {}
    return set(data) if isinstance(data, dict) else set()


def available(agent_dir: Path, env: dict[str, str] | None = None) -> set[str]:
    """Providers a tier's workers can call."""
    env = os.environ if env is None else env
    found = _keys(agent_dir / "auth.json") | _keys(agent_dir / "models.json", "providers")
    for provider, names in ENV_KEYS.items():
        if any(env.get(name) for name in names):
            found.add(provider)
    for name, value in env.items():
        if value and name.endswith("_API_KEY"):
            found.add(name[: -len("_API_KEY")].lower().replace("_", "-"))
    return found


def missing(models: dict[str, str], agent_dir: Path,
            env: dict[str, str] | None = None) -> dict[str, list[str]]:
    """{provider: [what uses it]} for the providers a tier needs but cannot call."""
    have = available(agent_dir, env)
    need: dict[str, list[str]] = {}
    for label, model in models.items():
        provider = provider_of(model)
        if provider and provider not in have:
            need.setdefault(provider, []).append(f"{label} ({model})")
    return need


_NO_KEY = re.compile(r"No API key found for ([\w-]+(?:\.[\w-]+)*)")
_PATH = re.compile(r"(?:[A-Za-z]:)?(?:/[\w.@+~-]+){2,}/?")


def explain(text: str) -> tuple[str, dict[str, str]] | None:
    """An i18n key and values for errors with a known remedy, or None."""
    match = _NO_KEY.search(text)
    if match:
        return "error.no_login", {"provider": match.group(1)}
    return None


def scrub(text: str) -> str:
    """Drop host paths and Pi's terminal-only hints from an error shown in Discord."""
    lines = [line for line in text.splitlines()
             if not line.strip().startswith(("Use /login", "See:"))]
    return _PATH.sub("…", "\n".join(lines)).strip()
