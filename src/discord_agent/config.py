"""Instance paths and environment.

Committed code lives in the repo; settings, secrets and generated state live in the
instance directory (``discord_agent_tools.instance``; ``DAGENT_HOME``, default
``~/.local/state/discord-agent``):

    env, agent.yaml, policy.yaml, profiles.yaml   settings
    secrets/                                      tool_hmac_key, admin_token, discord_token
    state.db                                      daemon store (sessions, guilds, jobs, usage)
    memory/                                       notes (tools service)
    agents/<tier>/                                Pi agent dir per tier (provider auth)
    workspaces/<tier>/                            rendered Pi working directory (.pi/)
    sessions/<tier>/<place>/                      Pi session files, one folder per server
    scratch/<tier>/<place>/<session>/             bash working directory
    attachments/, audit/, run/                    downloads, logs, sockets and pid files
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from discord_agent_tools import instance

REPO = Path(__file__).resolve().parents[2]
_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")


def place_dir(guild_id: str | None, surface: str = "discord") -> str:
    """A folder name for where a session lives: ``g<guild>``, ``dm`` or the surface."""
    if guild_id:
        return "g" + _SAFE.sub("_", str(guild_id))
    return "dm" if surface in ("discord", "schedule") else _SAFE.sub("_", surface or "local")


@dataclass(frozen=True)
class Paths:
    repo: Path
    home: Path

    def workspace(self, tier: str) -> Path:
        return self.home / "workspaces" / tier

    def agent_dir(self, tier: str) -> Path:
        return self.home / "agents" / tier

    def sessions(self, tier: str, place: str = "local") -> Path:
        return self.home / "sessions" / tier / place

    def scratch(self, tier: str, place: str = "local", session_id: str | None = None) -> Path:
        """Working directory of bash commands; the only place bash-sandbox may write."""
        base = self.home / "scratch" / tier / place
        return base / _SAFE.sub("_", session_id) if session_id else base

    @property
    def secrets(self) -> Path:
        return self.home / "secrets"

    @property
    def run(self) -> Path:
        return self.home / "run"

    @property
    def state_db(self) -> Path:
        return self.home / "state.db"

    @property
    def audit(self) -> Path:
        return Path(os.environ.get("DAGENT_AUDIT_DIR") or self.home / "audit")

    @property
    def admin_socket(self) -> Path:
        return Path(os.environ.get("DAGENT_ADMIN_SOCKET") or self.run / "admin.sock")

    def secret(self, name: str) -> Path:
        return self.secrets / name

    def _config(self, env: str, name: str) -> Path:
        override = os.environ.get(env)
        if override:
            return Path(override).expanduser()
        found = self.home / name
        return found if found.is_file() else self.repo / "config" / name.replace(".yaml", ".example.yaml")

    @property
    def profiles_file(self) -> Path:
        return self._config("DAGENT_PROFILES", "profiles.yaml")

    @property
    def policy_file(self) -> Path:
        return self._config("DAGENT_POLICY", "policy.yaml")

    @property
    def example_policy(self) -> Path:
        return self.repo / "config" / "policy.example.yaml"


def paths() -> Paths:
    return Paths(repo=REPO, home=instance.home())


def tools_url() -> str:
    return os.environ.get("DAGENT_TOOLS_URL", "http://127.0.0.1:8765/mcp")


def discord_mcp_url() -> str:
    return os.environ.get("DAGENT_DISCORD_MCP_URL", "http://127.0.0.1:8767/mcp")


def checkout_sha() -> str:
    """The commit this code was checked out at (DAGENT_BUILD wins, e.g. in deployments)."""
    explicit = os.environ.get("DAGENT_BUILD")
    if explicit:
        return explicit
    try:
        return subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short=12", "HEAD"],
                              capture_output=True, text=True, check=True, timeout=5).stdout.strip()
    except Exception:  # noqa: BLE001 - informational only
        return "unknown"
