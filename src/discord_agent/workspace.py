"""Resolve what a worker gets from the agent config: tools, prompts, skills, MCP servers.

Each tier has a rendered working directory ``<home>/workspaces/<tier>/`` holding a
generated ``.pi/`` (settings, MCP servers, APPEND_SYSTEM.md). Everything that depends
on the surface or the place (exec note, surface prompts, saved preferences) is added
per worker by the backend (``discord_agent.backends.pi_rpc.launch``).
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path

from discord_agent import execmode
from discord_agent.config import Paths, discord_mcp_url, tools_url
from discord_agent.settings import AgentConfig, expand
from discord_agent_tools import registry
from discord_agent_tools.redact import Denylist
from discord_agent_tools.registry import ToolDef
from discord_agent_tools.server import daemon_tools, tool_tiers

log = logging.getLogger(__name__)

BUILTIN_TOOLS = ("read", "bash", "edit", "write", "grep", "find", "ls", "powershell")
FILE_TOOLS = ("read", "grep", "find", "ls", "tool_search")
KNOWLEDGE_ENTRY_POINTS = "discord_agent.knowledge"
MCP_KEYS_DROPPED = ("tiers", "when_env", "secrets", "tools")


class WorkspaceError(Exception):
    pass


@dataclass
class Runtime:
    """The resolved agent: config, instance paths and the tools service's tool table."""

    config: AgentConfig
    paths: Paths
    tools: list[ToolDef] = field(default_factory=list)

    @classmethod
    def load(cls, config: AgentConfig, paths: Paths, *, load_tools: bool = True) -> Runtime:
        tools = registry.load(config.tools.plugins, config.tools.settings) if load_tools else []
        return cls(config=config, paths=paths, tools=tools)

    @property
    def mcp_id(self) -> str:
        return self.config.branding.mcp_id

    # -- tools ---------------------------------------------------------------------

    def _servers_for(self, tier: str) -> dict[str, dict]:
        out = {}
        for name, server in self.config.mcp_servers.items():
            if server.tiers and tier not in server.tiers:
                continue
            if server.when_env and not os.environ.get(server.when_env):
                continue
            out[name] = server.model_dump(exclude_none=True)
        return out

    def worker_tools(self, tier: str, exec_mode: str) -> list[str]:
        if not execmode.tier_allows(self.config, tier, exec_mode):
            raise execmode.ExecModeError(f"exec mode {exec_mode!r} is never allowed in the {tier} tier")
        tier_cfg = self.config.tier(tier)
        # Granted MCP tools (run_python) already match mcp__<id>__*.
        extra = [t for t in execmode.granted_tools(exec_mode, self.mcp_id) if not t.startswith("mcp__")]
        files = list(FILE_TOOLS) if tier_cfg.file_tools else []
        servers = [f"mcp__{name}__{pattern}" for name, server in self._servers_for(tier).items()
                   for pattern in server.get("tools") or ["*"]]
        return [*extra, *files, f"mcp__{self.mcp_id}__*", "mcp__discord__*", *servers, *tier_cfg.tools]

    def denied_tools(self, exec_mode: str) -> list[str]:
        return execmode.denied_tools(exec_mode, self.mcp_id)

    def hidden_tools(self, tier: str) -> list[str]:
        table = tool_tiers(self.tools)
        daemon = daemon_tools(self.tools)
        return sorted(name for name, allowed in table.items() if tier not in allowed or name in daemon)

    # -- prompts, skills, knowledge -------------------------------------------------

    def _files(self, templates: list[str], **values: str) -> list[Path]:
        found = []
        for template in templates:
            text, optional = expand(template, **values)
            if "{" in text:
                continue  # a placeholder of another stage (e.g. {surface} at render time)
            path = Path(text)
            if path.exists():
                found.append(path)
            elif not optional:
                raise WorkspaceError(f"missing prompt or skill path: {path}")
        return found

    def skill_dirs(self, tier: str) -> list[Path]:
        return [p for p in self._files(self.config.skills, tier=tier) if p.is_dir()]

    def inline_playbooks(self, tier: str) -> str:
        """Tiers without `read` cannot load skills on demand; their playbooks are inlined
        into the system prompt instead."""
        sections = []
        for directory in self.skill_dirs(tier):
            for skill in sorted(directory.glob("*/SKILL.md")):
                body = skill.read_text()
                if body.startswith("---"):
                    body = body.split("---", 2)[2]
                sections.append(body.strip())
        return "\n\n".join(["# Playbooks", *sections]) if sections else ""

    def knowledge(self, tier: str) -> str:
        provider = self.config.knowledge.provider
        if provider == "none":
            return ""
        if provider == "static":
            parts = []
            for layer in self.config.layers:
                base = Path(layer)
                base = base.parent if base.is_file() else base
                path = base / "knowledge" / f"{tier}.md"
                if path.is_file():
                    parts.append(path.read_text().strip())
            return "\n\n".join(parts)
        if provider.startswith("ep:"):
            for entry in metadata.entry_points(group=KNOWLEDGE_ENTRY_POINTS):
                if entry.name == provider[3:]:
                    return str(entry.load()(tier, self.config, self.paths) or "")
            raise WorkspaceError(f"no knowledge provider entry point {provider[3:]!r}")
        raise WorkspaceError(f"unknown knowledge provider {provider!r}")

    def system_append(self, tier: str) -> str:
        """The per-tier system prompt: prompts without per-surface placeholders, inlined
        playbooks (no file tools), knowledge."""
        values = {"tier": tier, "agent": self.config.branding.name}
        parts = [p.read_text().strip() for p in self._files(
            [t for t in self.config.prompts if "{surface}" not in t], **values)]
        parts = [p.replace("{agent}", self.config.branding.name) for p in parts]
        if not self.config.tier(tier).file_tools:
            parts.append(self.inline_playbooks(tier))
        parts.append(self.knowledge(tier))
        return "\n\n".join(p for p in parts if p) + "\n"

    def surface_prompts(self, tier: str, surface: str) -> str:
        templates = [t for t in self.config.prompts if "{surface}" in t]
        files = self._files(templates, tier=tier, surface=surface)
        return "\n\n".join(p.read_text().strip() for p in files)

    def denylist(self) -> Denylist:
        paths = [Path(p) for p in self.config.denylists]
        instance_list = self.paths.home / "denylist.txt"
        if instance_list.is_file():
            paths.append(instance_list)
        lists = []
        for path in paths:
            try:
                lists.append(Denylist.load(path))
            except (OSError, ValueError, KeyError) as error:
                log.warning("denylist %s unreadable: %s", path, error)
        return Denylist.merge(lists)

    # -- rendering ----------------------------------------------------------------

    def mcp_config(self, tier: str) -> dict:
        servers: dict[str, dict] = {
            self.mcp_id: {
                "url": tools_url(),
                "headers": {"Authorization": "Bearer ${DAGENT_TOOL_TOKEN}"},
                "exposure": "direct",
                # run_python can take up to 300 s.
                "timeout": max(self.config.tools.timeout_s, 330),
                "description": f"Tools of {self.config.branding.name}.",
            },
            # Discord read / draft / schedule tools, served by the chat daemon; the same
            # signed token decides what a session may read and where it may post.
            "discord": {
                "url": discord_mcp_url(),
                "headers": {"Authorization": "Bearer ${DAGENT_TOOL_TOKEN}"},
                "exposure": "direct",
                "timeout": 60,
                "description": "Discord search and history in this server, drafts and "
                               "schedule proposals (a person confirms).",
            },
        }
        hidden = {name: "hidden" for name in self.hidden_tools(tier)}
        if hidden:
            servers[self.mcp_id]["toolExposure"] = hidden
        for name, server in self._servers_for(tier).items():
            servers[name] = {k: v for k, v in server.items() if k not in MCP_KEYS_DROPPED}
        return {"mcpServers": servers, "autoEnableCodemode": False}

    def render(self, tier: str) -> Path:
        workspace = self.paths.workspace(tier)
        pi_dir = workspace / ".pi"
        pi_dir.mkdir(parents=True, exist_ok=True)
        (pi_dir / "settings.json").write_text(json.dumps(
            {"quietStartup": True, "enableSkillCommands": True}, indent=2) + "\n")
        (pi_dir / "mcp.json").write_text(json.dumps(self.mcp_config(tier), indent=2) + "\n")
        (pi_dir / "APPEND_SYSTEM.md").write_text(self.system_append(tier))
        agent = self.paths.agent_dir(tier)
        agent.mkdir(parents=True, exist_ok=True)
        settings = agent / "settings.json"
        agent_settings = json.loads(settings.read_text()) if settings.is_file() else {}
        proxy = os.environ.get("DAGENT_HTTP_PROXY")
        if proxy:
            agent_settings["httpProxy"] = proxy
        settings.write_text(json.dumps(agent_settings, indent=2) + "\n")
        return workspace

    def render_all(self) -> list[Path]:
        return [self.render(tier) for tier in self.config.tier_names]

    def read_roots(self, tier: str, workspace_root: str | None = None) -> list[str]:
        roots = []
        for root in self.config.tier(tier).read_roots:
            roots.append(root.replace("{workspace}", str(self.paths.workspace(tier))))
        if workspace_root:
            roots.append(workspace_root)
        roots += [str(d) for d in self.skill_dirs(tier)]  # skills load through `read`
        return roots


EXEC_NOTES = {
    "none": "Code execution: none in this session. Answer from the tools; do not offer "
            "to run commands or scripts.",
    "run_python": "Code execution: the `run_python` tool runs a Python script in a fresh "
                  "sandbox per call: no network, files read-only, writes only to its "
                  "temporary directory, limited memory and time. Print compact results.",
    "bash-sandbox": "Code execution: `bash` runs inside an OS sandbox. Its working directory "
                    "is {cwd}; it may write only there{writable}. Files on this machine are "
                    "readable (credential paths and other conversations excepted); `uv run "
                    "--with <package>` can fetch packages from PyPI. Other network access, "
                    "local ports and SSH are blocked; a refused read or connection is the "
                    "sandbox working, not a fault to work around.",
    "bash": "Code execution: `bash` without an OS sandbox, on the operator's machine. Its "
            "working directory is {cwd}. Stay careful: no ssh, service control, pushes or "
            "deletions outside the working directory; the gate asks the operator before "
            "such commands.",
}


def exec_note(exec_mode: str, cwd: Path, writable: list[str] | None = None) -> str:
    extra = (" and in " + ", ".join(writable)) if writable else ""
    return EXEC_NOTES[exec_mode].format(cwd=cwd, writable=extra)
