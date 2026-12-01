"""Per-server configuration and how it is clamped by the owner's policy.

A server's effective configuration is built from three layers, later wins:
``policy.yaml`` ``guild_defaults`` -> the server's entry in ``policy.yaml``
``guilds:`` (file-managed) -> its runtime overlay in the store (edited with
``lazydcagent``, the admin API or ``/agent`` commands). The result is then clamped to
the owner's ceilings: no tier above the server's ``max_tier``, only models in
``allowed_models``, limits no looser than ``guild_defaults``.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from discord_agent_tools import tiers

ChannelMode = Literal["thread", "mention", "off"]
WhenBusyMode = Literal["follow_up", "steer", "interrupt"]
GUILD_STATUSES = ("pending", "active", "blocked", "left")


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", coerce_numbers_to_str=True)


class ChannelConfig(Model):
    tier: str | None = None
    mode: ChannelMode | None = None
    when_busy: WhenBusyMode | None = None
    profiles: list[str] | None = None
    default_profile: str | None = None
    allow_users: list[str] | None = None
    allow_roles: list[str] | None = None
    allow_everyone: bool | None = None
    readable_by_everyone: bool | None = None
    workspace: str | None = None
    publish_confirm: Literal["dm", "direct"] | None = None


class AdminsConfig(Model):
    users: list[str] = Field(default_factory=list)
    roles: list[str] = Field(default_factory=list)
    # Members with Discord's Manage Server permission administer the bot here too.
    trust_manage_guild: bool = True


class LimitsConfig(Model):
    per_user_per_hour: int | None = None
    daily_prompts: int | None = None
    daily_cost_usd: float | None = None
    max_concurrent_workers: int | None = None


class ModelPick(Model):
    model: str
    thinking: str = "medium"


class DiscordReadConfig(Model):
    enabled: bool = False


class PublishConfig(Model):
    confirm: Literal["dm", "direct"] = "dm"
    default_channel: str | None = None


class GuildSchedulerConfig(Model):
    enabled: bool = True
    max_jobs: int = 20
    min_interval_s: int = 900
    # Whether server admins (not only owners) may create jobs that run the model.
    admins_may_schedule_llm: bool = False


class GuildMemoryConfig(Model):
    enabled: bool = True
    read_global: bool = False


class GuildConfig(Model):
    max_tier: str | None = None
    default_tier: str | None = None     # unlisted channels; None: only listed channels
    mode: ChannelMode = "thread"
    when_busy: WhenBusyMode = "follow_up"
    profiles: list[str] = Field(default_factory=lambda: ["quick", "research"])
    default_profile: str | None = None
    locale: str | None = None
    timezone: str | None = None
    admins: AdminsConfig = Field(default_factory=AdminsConfig)
    allow_users: list[str] = Field(default_factory=list)
    allow_roles: list[str] = Field(default_factory=list)
    allow_everyone: bool = False
    blocked_roles: list[str] = Field(default_factory=list)  # role ids or names, e.g. "no-agent"
    channels: dict[str, ChannelConfig] = Field(default_factory=dict)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    models: dict[str, ModelPick] = Field(default_factory=dict)
    discord_read: DiscordReadConfig = Field(default_factory=DiscordReadConfig)
    publish: PublishConfig = Field(default_factory=PublishConfig)
    scheduler: GuildSchedulerConfig = Field(default_factory=GuildSchedulerConfig)
    memory: GuildMemoryConfig = Field(default_factory=GuildMemoryConfig)


def deep_merge(base: dict[str, Any], layer: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in (layer or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _cap_tier(tier: str | None, max_tier: str) -> str | None:
    if tier is None:
        return None
    try:
        return tier if tiers.rank(tier) <= tiers.rank(max_tier) else max_tier
    except ValueError:
        return None


def _min(a: float | None, b: float | None) -> float | None:
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


def effective(defaults: dict, file_entry: dict | None, overlay: dict | None, *,
              max_tier: str | None, allowed_models: dict[str, list[str]] | None = None,
              ) -> tuple[GuildConfig, list[str]]:
    """Merge the layers and clamp; returns the config and what was clamped (warnings)."""
    merged = deep_merge(deep_merge(defaults or {}, file_entry or {}), overlay or {})
    config = GuildConfig.model_validate(merged)
    warnings: list[str] = []
    ceiling = max_tier or config.max_tier or tiers.names()[0]
    config.max_tier = ceiling
    capped = _cap_tier(config.default_tier, ceiling)
    if capped != config.default_tier:
        warnings.append(f"default_tier {config.default_tier} lowered to {capped}")
        config.default_tier = capped
    for channel_id, channel in config.channels.items():
        capped = _cap_tier(channel.tier, ceiling)
        if capped != channel.tier:
            warnings.append(f"channel {channel_id} tier {channel.tier} lowered to {capped}")
            channel.tier = capped
    base = GuildConfig.model_validate(defaults or {})
    for field in ("per_user_per_hour", "daily_prompts", "daily_cost_usd", "max_concurrent_workers"):
        limit = getattr(base.limits, field)
        value = getattr(config.limits, field)
        clamped = _min(value, limit)
        if clamped != value:
            warnings.append(f"limits.{field} {value} lowered to {clamped}")
        setattr(config.limits, field, clamped)
    if config.scheduler.min_interval_s < base.scheduler.min_interval_s:
        warnings.append(f"scheduler.min_interval_s raised to {base.scheduler.min_interval_s}")
        config.scheduler.min_interval_s = base.scheduler.min_interval_s
    if allowed_models:
        flat = {m for models in allowed_models.values() for m in models}
        for profile, pick in list(config.models.items()):
            if pick.model not in flat:
                warnings.append(f"models.{profile} {pick.model} is not allowed; removed")
                del config.models[profile]
    return config, warnings
