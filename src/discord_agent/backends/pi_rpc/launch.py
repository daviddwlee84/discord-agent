"""Build the exact Pi command line and environment for a worker.

The same argv and environment are used by the terminal (`discord-agent dev pi`) and
the daemon (RPC), so both entry points see one agent.

Isolation flags, always passed:
  -nc            no AGENTS.md/CLAUDE.md discovery (no private instructions of an
                 enclosing checkout ever load into a bot session)
  --approve      trust the generated .pi/ (headless Pi silently ignores untrusted config)
  -ne -e ...     only the extensions named here (no user extensions, no codemode)
  -ns --skill    only the configured skills (not ~/.agents/skills)
  -np            no prompt templates
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from discord_agent import execmode
from discord_agent.agent.backend import SessionSpec
from discord_agent.config import place_dir
from discord_agent.workspace import BUILTIN_TOOLS, Runtime, exec_note

SECRET_ENV = ("DAGENT_TOOL_HMAC_KEY", "DAGENT_TOOL_HMAC_KEY_FILE", "DISCORD_TOKEN",
              "DAGENT_ADMIN_TOKEN")


@dataclass(frozen=True)
class Placement:
    """Where a worker's session lives (decides its folders and bound workspace)."""

    surface: str = "terminal"
    guild_id: str | None = None
    session_id: str | None = None
    workspace_root: str | None = None   # a bound workspace directory
    workspace_writable: bool = False

    @property
    def place(self) -> str:
        return place_dir(self.guild_id, self.surface)


def pi_binary(runtime: Runtime) -> str:
    local = runtime.paths.repo / "node_modules" / ".bin" / "pi"
    return str(local) if local.exists() else os.environ.get("DAGENT_PI_BIN", "pi")


def gate_extension(runtime: Runtime) -> str:
    return str(runtime.paths.repo / "extensions" / "gate.ts")


def bash_cwd(runtime: Runtime, spec: SessionSpec, placement: Placement) -> Path:
    if placement.workspace_root:
        return Path(placement.workspace_root)
    return runtime.paths.scratch(spec.tier, placement.place, placement.session_id)


def pi_argv(runtime: Runtime, spec: SessionSpec, *, rpc: bool, placement: Placement,
            memory_note: str = "", fork_from: Path | None = None) -> list[str]:
    """``spec.exec_mode`` must already be ceiling-checked (``execmode.check_ceiling``)."""
    tools = runtime.worker_tools(spec.tier, spec.exec_mode)
    argv = [pi_binary(runtime)]
    if rpc:
        argv += ["--mode", "rpc"]
    argv += ["-nc", "--approve", "-ne", "-e", gate_extension(runtime)]
    for extension in runtime.config.extension_paths(spec.tier):
        if extension == "builtin:tool-search" and "tool_search" not in tools:
            continue
        argv += ["-e", extension]
    if "tool_search" in tools and "builtin:tool-search" not in runtime.config.extension_paths(spec.tier):
        argv += ["-e", "builtin:tool-search"]
    argv += ["-ns"]
    if "read" in tools:  # skills load through `read`; other tiers get them inlined
        for skills in runtime.skill_dirs(spec.tier):
            argv += ["--skill", str(skills)]
    argv += ["-np", "--session-dir", str(runtime.paths.sessions(spec.tier, placement.place))]
    writable = [placement.workspace_root] if placement.workspace_root and placement.workspace_writable else []
    notes = [exec_note(spec.exec_mode, bash_cwd(runtime, spec, placement), writable),
             runtime.surface_prompts(spec.tier, placement.surface), memory_note]
    argv += ["--append-system-prompt", "\n\n".join(n for n in notes if n)]
    if fork_from is not None:
        argv += ["--fork", str(fork_from)]
    if placement.session_id:
        argv += ["--session-id", placement.session_id]
    argv += ["--model", spec.model, "--thinking", spec.thinking]
    argv += ["--tools", ",".join(tools)]
    blocked = [t for t in BUILTIN_TOOLS if t not in tools]
    blocked += [t for t in runtime.denied_tools(spec.exec_mode) if t not in blocked]
    argv += ["--exclude-tools", ",".join([*blocked, "codemode"])]
    return argv


def pi_env(runtime: Runtime, spec: SessionSpec, token: str, *, placement: Placement,
           base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(base if base is not None else os.environ)
    for key in SECRET_ENV:
        env.pop(key, None)  # workers never hold the signing key, the bot or admin token
    # Secrets of configured MCP servers reach only the tiers that may use them.
    allowed = runtime._servers_for(spec.tier)
    for name, server in runtime.config.mcp_servers.items():
        if name not in allowed:
            for secret in server.secrets:
                env.pop(secret, None)
    tier_cfg = runtime.config.tier(spec.tier)
    tools = runtime.worker_tools(spec.tier, spec.exec_mode)
    scratch = runtime.paths.scratch(spec.tier, placement.place, placement.session_id)
    scratch.mkdir(parents=True, exist_ok=True)
    runtime.paths.sessions(spec.tier, placement.place).mkdir(parents=True, exist_ok=True)
    env.update({
        "PI_CODING_AGENT_DIR": str(runtime.paths.agent_dir(spec.tier)),
        "DAGENT_TIER": spec.tier,
        "DAGENT_PROFILE": spec.profile,
        "DAGENT_TOOL_TOKEN": token,
        "DAGENT_SURFACE": placement.surface,
        "DAGENT_EXEC": spec.exec_mode,
        "DAGENT_FILE_TOOLS": "1" if tier_cfg.file_tools else "0",
        "DAGENT_BASH_ALLOWED": "1" if "bash" in tools else "0",
        "DAGENT_ALLOWED_TOOLS": ",".join(tools),
        "DAGENT_DENIED_TOOLS": ",".join(runtime.denied_tools(spec.exec_mode)),
        "DAGENT_DENY_PATHS": os.pathsep.join(
            str(p) for p in execmode.credential_paths(Path.home(), runtime.paths.home)),
        "DAGENT_SCRATCH": str(scratch),
        "DAGENT_BASH_CWD": str(bash_cwd(runtime, spec, placement)),
        "DAGENT_TIERS": ",".join(runtime.config.tier_names),
    })
    if placement.workspace_root and placement.workspace_writable:
        env["DAGENT_WRITABLE_ROOTS"] = placement.workspace_root
    else:
        env.pop("DAGENT_WRITABLE_ROOTS", None)
    if tier_cfg.file_tools:
        env["DAGENT_READ_ROOTS"] = os.pathsep.join(
            runtime.read_roots(spec.tier, placement.workspace_root))
    else:
        env.pop("DAGENT_READ_ROOTS", None)
    return env
