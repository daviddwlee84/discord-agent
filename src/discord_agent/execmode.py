"""Execution modes: whether, and how, a worker may run code it writes.

  none          no code execution (tools only, plus path-gated file reads where the
                tier has file tools).
  run_python    the tools service's ``run_python`` tool: one transient sandbox per
                call (no network, file system read-only).
  bash-sandbox  Pi's bash, every command wrapped by an OS sandbox: credential paths
                unreadable, writes limited to scratch (or a writable workspace),
                network allowlist.
  bash          Pi's bash without an OS sandbox. The gate rules still apply.

The mode is resolved like the model (``profiles.yaml`` defaults per tier and profile,
guild, channel and user overrides, ``--exec`` at the terminal), then checked against
two ceilings: the tier's ``max_exec`` from the agent config, and the hard ceiling of
the surface that lives here, in code, so no configuration can raise it. A worker
whose mode is above a ceiling refuses to start; it is never downgraded silently.

Hard ceilings by surface (where the answer is read):
  terminal   every mode (the operator is present)
  discord    at most bash-sandbox (unsandboxed bash needs the operator)
  web        at most bash-sandbox
  schedule   at most run_python (nobody is watching a scheduled run)
"""

from __future__ import annotations

from pathlib import Path

from discord_agent.settings import EXEC_MODES, AgentConfig

HARD_CEILINGS: dict[str, str] = {
    "terminal": "bash",
    "discord": "bash-sandbox",
    "web": "bash-sandbox",
    "schedule": "run_python",
}

# Tools that exist only in the modes that grant them; every other mode excludes them.
def mode_tools(mcp_id: str = "agent") -> dict[str, tuple[str, ...]]:
    return {
        "none": (),
        "run_python": (f"mcp__{mcp_id}__run_python",),
        "bash-sandbox": ("bash",),
        "bash": ("bash",),
    }


# Credential locations no tool may read, in any mode: relative to $HOME, and to the
# instance directory. The OS sandbox denies the same list to bash-sandbox commands.
HOME_CREDENTIALS = (
    ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".netrc", ".git-credentials",
    ".npmrc", ".pypirc", ".config/gh", ".config/sops", ".config/gcloud", ".codex", ".pi",
    ".claude", ".claude.json", "Library/Keychains",
)
# sessions and attachments hold other conversations (other servers): never readable.
INSTANCE_CREDENTIALS = ("secrets", "env", "agents", "state.db", "memory", "audit", "run",
                        "sessions", "attachments")


class ExecModeError(ValueError):
    pass


def _rank(mode: str) -> int:
    return EXEC_MODES.index(mode)


def ceiling(config: AgentConfig, tier: str, surface: str) -> str:
    """The highest mode allowed: the lower of the tier's limit and the hard ceiling."""
    hard = HARD_CEILINGS.get(surface)
    if hard is None:
        raise ExecModeError(f"unknown surface {surface!r}")
    wanted = config.tier(tier).exec_limit(surface)
    return wanted if _rank(wanted) <= _rank(hard) else hard


def check_ceiling(config: AgentConfig, tier: str, surface: str, mode: str) -> str:
    if mode not in EXEC_MODES:
        raise ExecModeError(f"unknown exec mode {mode!r} (one of {', '.join(EXEC_MODES)})")
    limit = ceiling(config, tier, surface)
    if _rank(mode) > _rank(limit):
        raise ExecModeError(
            f"exec mode {mode!r} is above the {tier} ceiling on {surface} (at most {limit})")
    # bash and bash-sandbox are different kinds, not only levels: a sandboxed ceiling
    # never admits unsandboxed bash (covered by the ranking) and run_python never
    # implies bash.
    return mode


def tier_allows(config: AgentConfig, tier: str, mode: str) -> bool:
    """Whether any surface allows ``mode`` for ``tier`` (a backstop for tool selection)."""
    return any(_rank(mode) <= _rank(ceiling(config, tier, s)) for s in HARD_CEILINGS)


def granted_tools(mode: str, mcp_id: str = "agent") -> tuple[str, ...]:
    return mode_tools(mcp_id)[mode]


def denied_tools(mode: str, mcp_id: str = "agent") -> list[str]:
    table = mode_tools(mcp_id)
    gated = sorted({tool for tools in table.values() for tool in tools})
    return [tool for tool in gated if tool not in table[mode]]


def credential_paths(home: Path, instance_home: Path) -> list[Path]:
    return ([home / rel for rel in HOME_CREDENTIALS]
            + [instance_home / rel for rel in INSTANCE_CREDENTIALS])
