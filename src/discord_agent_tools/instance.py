"""The instance directory, shared by the daemon side and the tools service.

An instance is one directory outside every checkout, so that worktrees, the
submodule checkout and a deployed image all run against the same state:

- ``env``: settings in ``KEY=VALUE`` lines (see ``config/env.example``)
- ``secrets/``: the tool-token signing key
- generated state: knowledge packs, rendered workspaces, Pi agent dirs, sessions,
  evals, the tools audit log

``DAGENT_HOME`` selects it; the default is ``$XDG_STATE_HOME/discord-agent``
(``~/.local/state/discord-agent``).
"""

from __future__ import annotations

import os
from pathlib import Path

ENV_FILE = "env"


def home() -> Path:
    explicit = os.environ.get("DAGENT_HOME")
    if explicit:
        return Path(explicit).expanduser().resolve()
    state = os.environ.get("XDG_STATE_HOME") or "~/.local/state"
    return (Path(state).expanduser() / "discord-agent").resolve()


def parse_env(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key.isidentifier():
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key] = value
    return values


def load_env() -> Path | None:
    """Load ``<home>/env`` into ``os.environ`` without overriding what is set.

    ``DAGENT_HOME`` itself can only come from the real environment. Relative
    paths in values are not rewritten, so the file should use absolute ones.
    """
    path = home() / ENV_FILE
    if not path.is_file():
        return None
    for key, value in parse_env(path.read_text()).items():
        os.environ.setdefault(key, os.path.expanduser(value) if value.startswith("~") else value)
    return path


def default_key_file() -> Path:
    return home() / "secrets" / "tool_hmac_key"
