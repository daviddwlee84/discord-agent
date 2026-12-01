"""Model and exec mode per (tier, profile), with guild, channel and user overrides.

``profiles.yaml`` decides provider, model, thinking level and exec mode; changing
them is a config edit (or ``/model``), never a code change. Resolution order, later
wins: ``defaults[tier][profile]`` -> ``defaults["*"][profile]`` fallback ->
``overrides.guilds[id][profile]`` -> ``overrides.channels[id][profile]`` ->
``overrides.users[id][profile]``.

``exec`` is a mode name, or a mapping from surface (terminal, discord, schedule, web)
to a mode with an optional ``default`` entry. The resolved mode is still checked
against the ceilings (``discord_agent.execmode``) before a worker starts.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from discord_agent.settings import EXEC_MODES, SURFACES

THINKING = ("off", "minimal", "low", "medium", "high", "xhigh", "max")


@dataclass(frozen=True)
class ModelChoice:
    model: str  # "provider/model-id", as accepted by `pi --model`
    thinking: str = "medium"

    def __post_init__(self) -> None:
        if "/" not in self.model:
            raise ValueError(f"model must be 'provider/model-id', got {self.model!r}")
        if self.thinking not in THINKING:
            raise ValueError(f"thinking must be one of {THINKING}, got {self.thinking!r}")

    @property
    def provider(self) -> str:
        return self.model.split("/", 1)[0]


class Profiles:
    def __init__(self, data: dict, profile_names: list[str] | tuple[str, ...] = ("quick", "research")):
        self.data = data or {}
        self.names = tuple(profile_names)

    @classmethod
    def load(cls, path: Path, profile_names: list[str] | tuple[str, ...] = ("quick", "research")) -> Profiles:
        return cls(yaml.safe_load(path.read_text()) or {}, profile_names)

    def _merged(self, tier: str, profile: str, channel_id: str | None, user_id: str | None,
                guild_id: str | None = None) -> dict:
        if profile not in self.names:
            raise ValueError(f"unknown profile {profile!r} (one of {', '.join(self.names)})")
        defaults = self.data.get("defaults") or {}
        base = (defaults.get(tier) or {}).get(profile) or (defaults.get("*") or {}).get(profile)
        if not base:
            raise ValueError(f"profiles: no defaults for {tier}/{profile}")
        merged = dict(base)
        overrides = self.data.get("overrides") or {}
        for scope, key in (("guilds", guild_id), ("channels", channel_id), ("users", user_id)):
            if key is not None:
                merged.update(((overrides.get(scope) or {}).get(str(key)) or {}).get(profile) or {})
        return merged

    def resolve(self, tier: str, profile: str, channel_id: str | None = None,
                user_id: str | None = None, guild_id: str | None = None) -> ModelChoice:
        merged = self._merged(tier, profile, channel_id, user_id, guild_id)
        thinking = merged.get("thinking", "medium")
        if thinking is False:  # YAML 1.1 reads a bare `off` as false
            thinking = "off"
        return ModelChoice(model=str(merged["model"]), thinking=str(thinking))

    def title_model(self, tier: str) -> str:
        """The light model that names threads: ``titles.<tier>``, ``titles.default``, or
        the tier's first profile's model."""
        titles = self.data.get("titles") or {}
        model = titles.get(tier) or titles.get("default")
        return str(model) if model else self.resolve(tier, self.names[0]).model

    def resolve_exec(self, tier: str, profile: str, surface: str, channel_id: str | None = None,
                     user_id: str | None = None, guild_id: str | None = None) -> str:
        """The configured exec mode (default ``none``); not yet ceiling-checked."""
        if surface not in SURFACES:
            raise ValueError(f"unknown surface {surface!r}")
        value = self._merged(tier, profile, channel_id, user_id, guild_id).get("exec", "none")
        if isinstance(value, dict):
            value = value.get(surface, value.get("default", "none"))
        if value not in EXEC_MODES:
            raise ValueError(f"profiles: exec must be one of {EXEC_MODES}, got {value!r}")
        return str(value)

    def models_in_use(self) -> set[str]:
        found = set()
        for tiers in (self.data.get("defaults") or {}).values():
            for spec in (tiers or {}).values():
                if isinstance(spec, dict) and spec.get("model"):
                    found.add(str(spec["model"]))
        return found
