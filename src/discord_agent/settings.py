"""The agent configuration: ``agent.yaml`` plus the agent packs it names.

Layers, later wins: the built-in ``core`` pack, then each pack listed in ``packs:``
(in order), then the instance ``$DAGENT_HOME/agent.yaml``. Within a layer, relative
paths (prompts, skills, extensions, denylists, knowledge) resolve against that
layer's directory. Lists of resources (prompts, skills, extensions, denylists)
accumulate across layers; mappings merge key by key; scalars and ``tiers`` /
``profiles`` replace.

Safety does not depend on this file: exec-mode ceilings live in code
(``discord_agent.execmode``) and only ever lower what a tier asks for here.
"""

from __future__ import annotations

import os
from importlib import metadata, resources
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from discord_agent_tools import instance, tiers
from discord_agent_tools.redact import RedactionRule

EXEC_MODES = ("none", "run_python", "bash-sandbox", "bash")
SURFACES = ("terminal", "discord", "schedule", "web")
PACK_ENTRY_POINTS = "discord_agent.packs"
INSTANCE_ONLY = ("packs",)
ACCUMULATE = ("prompts", "skills", "extensions", "denylists")


class ConfigError(Exception):
    pass


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TierConfig(Model):
    name: str
    description: str = ""
    # Path tools (read, grep, find, ls) and on-demand skills. Off: skills are inlined.
    file_tools: bool = False
    # Extra directories path tools may read (``{workspace}`` = the rendered workspace).
    read_roots: list[str] = Field(default_factory=list)
    # Who may ask where no allow list is set: everyone who can read the place, or admins.
    invoke_default: Literal["everyone", "admins"] = "everyone"
    # Highest exec mode per surface (``default`` for the rest); code ceilings cap it.
    max_exec: dict[str, str] = Field(default_factory=dict)
    # Extra Pi tool patterns allowed in this tier (e.g. "mcp__grafana__*").
    tools: list[str] = Field(default_factory=list)
    # A channel at this tier must be hidden from @everyone unless the policy says so.
    require_hidden: bool = False

    @field_validator("max_exec")
    @classmethod
    def _modes(cls, value: dict[str, str]) -> dict[str, str]:
        for surface, mode in value.items():
            if mode not in EXEC_MODES:
                raise ValueError(f"max_exec.{surface}: unknown exec mode {mode!r}")
            if surface not in (*SURFACES, "default"):
                raise ValueError(f"max_exec: unknown surface {surface!r}")
        return value

    def exec_limit(self, surface: str) -> str:
        return self.max_exec.get(surface, self.max_exec.get("default", "none"))


class ProfileConfig(Model):
    description: str = ""
    # Default exec mode etc. live in profiles.yaml; this is only how a profile behaves.
    thinking_hint: str = ""


class WorkspaceConfig(Model):
    """A directory a channel can be bound to (Kimaki-style project channels)."""

    root: str
    description: str = ""
    writable: bool = False  # bash-sandbox may write here (else only scratch)
    tiers: list[str] = Field(default_factory=list)  # tiers allowed to bind it; empty = top only


class McpServerConfig(Model):
    model_config = ConfigDict(extra="allow")
    tiers: list[str] = Field(default_factory=list)  # empty: every tier
    when_env: str | None = None   # only when this variable is set
    secrets: list[str] = Field(default_factory=list)  # env vars passed only to these tiers
    tools: list[str] = Field(default_factory=lambda: ["*"])  # allow list (Pi tool patterns)


class ExtensionRef(Model):
    path: str
    tiers: list[str] = Field(default_factory=list)


class ToolsConfig(Model):
    plugins: list[str] = Field(default_factory=lambda: ["core.memory", "core.clock",
                                                        "core.run_python", "ep:*"])
    settings: dict[str, dict[str, Any]] = Field(default_factory=dict)
    timeout_s: int = 120


class KnowledgeConfig(Model):
    provider: str = "static"  # none | static | ep:<name>


class RedactionConfig(Model):
    pattern: str
    replacement: str = "<redacted>"
    below: str | None = None


class SchedulerConfig(Model):
    enabled: bool = True
    min_interval_s: int = 900
    max_jobs_per_guild: int = 20


class BrandingConfig(Model):
    name: str = "Agent"
    mcp_id: str = "agent"
    custom_id_prefix: str = "dagent"
    thread_prefix: str = ""


class AgentConfig(Model):
    name: str = "discord-agent"
    locale: str = "en"
    timezone: str = "UTC"
    backend: Literal["pi-rpc"] = "pi-rpc"
    packs: list[str] = Field(default_factory=list)
    tiers: list[TierConfig] = Field(default_factory=list)
    profiles: dict[str, ProfileConfig] = Field(default_factory=dict)
    default_profile: str = "quick"
    prompts: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    extensions: list[str | ExtensionRef] = Field(default_factory=list)
    mcp_servers: dict[str, McpServerConfig] = Field(default_factory=dict)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    knowledge: KnowledgeConfig = Field(default_factory=KnowledgeConfig)
    denylists: list[str] = Field(default_factory=list)
    redaction: list[RedactionConfig] | None = None
    workspaces: dict[str, WorkspaceConfig] = Field(default_factory=dict)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    branding: BrandingConfig = Field(default_factory=BrandingConfig)
    # Directories of the layers that contributed (resolved; informational).
    layers: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> AgentConfig:
        if not self.tiers:
            raise ValueError("at least one tier is required")
        names = [t.name for t in self.tiers]
        if len(set(names)) != len(names):
            raise ValueError(f"duplicate tier names: {names}")
        if self.default_profile not in self.profiles:
            raise ValueError(f"default_profile {self.default_profile!r} is not a profile")
        for name, server in self.mcp_servers.items():
            unknown = set(server.tiers) - set(names)
            if unknown:
                raise ValueError(f"mcp_servers.{name}: unknown tiers {sorted(unknown)}")
        return self

    # -- lookups -----------------------------------------------------------------

    @property
    def tier_names(self) -> list[str]:
        return [t.name for t in self.tiers]

    def tier(self, name: str) -> TierConfig:
        for tier in self.tiers:
            if tier.name == name:
                return tier
        raise ConfigError(f"unknown tier {name!r} (configured: {', '.join(self.tier_names)})")

    @property
    def top_tier(self) -> str:
        return self.tiers[-1].name

    def redaction_rules(self) -> list[RedactionRule]:
        if self.redaction is None:
            return [RedactionRule(r"(?<![\w.])\d{11,20}(?![\w.])", "<id>", below=self.top_tier)]
        return [RedactionRule(r.pattern, r.replacement, r.below) for r in self.redaction]

    def extension_paths(self, tier: str) -> list[str]:
        out = []
        for ext in self.extensions:
            ref = ext if isinstance(ext, ExtensionRef) else ExtensionRef(path=ext)
            if not ref.tiers or tier in ref.tiers:
                out.append(ref.path)
        return out


# -- loading ------------------------------------------------------------------------


def core_dir() -> Path:
    return Path(str(resources.files("discord_agent") / "core"))


def _read_yaml(path: Path) -> dict:
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as error:
        raise ConfigError(f"{path}: {error}") from error
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a mapping")
    return data


def _resolve_paths(layer: dict, base: Path) -> dict:
    """Make a layer's resource paths absolute (``core:``/``builtin:`` stay as they are)."""

    def fix(value: str) -> str:
        if not isinstance(value, str) or value.startswith(("builtin:", "core:", "/", "~")):
            return os.path.expanduser(value) if isinstance(value, str) else value
        return str(base / value)

    out = dict(layer)
    for key in ("prompts", "skills", "denylists"):
        if key in out:
            out[key] = [fix(v) for v in out[key] or []]
    if "extensions" in out:
        out["extensions"] = [fix(e) if isinstance(e, str) else {**e, "path": fix(e["path"])}
                             for e in out["extensions"] or []]
    if "workspaces" in out:
        out["workspaces"] = {k: {**v, "root": fix(v["root"])} for k, v in
                             (out["workspaces"] or {}).items()}
    if "tiers" in out:
        out["tiers"] = [{**t, "read_roots": [fix(r) if not r.startswith("{") else r
                                             for r in t.get("read_roots") or []]}
                        for t in out["tiers"] or []]
    return out


def _merge(base: dict, layer: dict) -> dict:
    merged = dict(base)
    for key, value in layer.items():
        if key in ACCUMULATE:
            merged[key] = [*(merged.get(key) or []), *(value or [])]
        elif key in ("mcp_servers", "workspaces") and isinstance(value, dict):
            merged[key] = {**(merged.get(key) or {}), **value}
        elif key in ("tools", "knowledge", "scheduler", "branding") and isinstance(value, dict):
            merged[key] = {**(merged.get(key) or {}), **value}
        else:
            merged[key] = value
    return merged


def find_pack(ref: str, relative_to: Path) -> Path:
    """A pack directory from a path or ``ep:<name>`` (entry point returning a path)."""
    if ref.startswith("ep:"):
        name = ref[3:]
        for entry in metadata.entry_points(group=PACK_ENTRY_POINTS):
            if entry.name == name:
                target = entry.load()
                return Path(str(target() if callable(target) else target)).resolve()
        raise ConfigError(f"no agent pack entry point named {name!r}")
    path = Path(os.path.expanduser(ref))
    if not path.is_absolute():
        path = relative_to / path
    if not (path / "pack.yaml").is_file():
        raise ConfigError(f"{path} is not an agent pack (no pack.yaml)")
    return path.resolve()


def agent_file(home: Path | None = None) -> Path | None:
    explicit = os.environ.get("DAGENT_AGENT_CONFIG")
    if explicit:
        return Path(explicit).expanduser()
    path = (home or instance.home()) / "agent.yaml"
    return path if path.is_file() else None


def load(path: Path | None = None, *, home: Path | None = None,
         configure_tiers: bool = True) -> AgentConfig:
    """Load core + packs + the instance file, validate, and publish the tier order."""
    core = core_dir()
    core_layer = _read_yaml(core / "pack.yaml")
    core_layer.pop("name", None)
    merged = _resolve_paths(core_layer, core)
    layers = [str(core)]
    path = path or agent_file(home)
    instance_layer: dict = {}
    if path is not None:
        instance_layer = _read_yaml(path)
        for ref in instance_layer.get("packs") or []:
            pack_dir = find_pack(ref, path.parent)
            layer = _read_yaml(pack_dir / "pack.yaml")
            for key in INSTANCE_ONLY:
                layer.pop(key, None)
            layer.pop("name", None)
            merged = _merge(merged, _resolve_paths(layer, pack_dir))
            layers.append(str(pack_dir))
        merged = _merge(merged, _resolve_paths(instance_layer, path.parent))
        layers.append(str(path))
    merged["layers"] = layers
    try:
        config = AgentConfig.model_validate(merged)
    except ValueError as error:
        raise ConfigError(f"agent config: {error}") from error
    if configure_tiers:
        tiers.configure(config.tier_names)
    os.environ.setdefault("DAGENT_TIMEZONE", config.timezone)
    os.environ["DAGENT_MCP_ID"] = config.branding.mcp_id
    return config


def expand(template: str, **values: str) -> tuple[str, bool]:
    """Fill ``{tier}``-style placeholders; a trailing ``?`` marks the path optional."""
    optional = template.endswith("?")
    text = template[:-1] if optional else template
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text, optional
