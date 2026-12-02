"""Audience tiers and permissions.

What may be shown depends on who can read the output, not on who asked: a thread is
shared, and earlier tool output stays in the session context. So a session's tier is
fixed when it is created from the audience (the channel's tier, or the user's DM
tier) and is never lowered; before each prompt the session tier must not exceed the
tier of the place the answer will be posted.

``policy.yaml`` belongs to the bot's owners: who the owners are, how new servers are
onboarded, the defaults and ceilings every server is clamped to, the allowed models,
DMs, and servers managed in the file. Per-server settings edited at runtime live in
the store (``discord_agent.guilds``); a ``Place`` carries the effective result.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from discord_agent.guilds import ChannelConfig, GuildConfig
from discord_agent_tools import tiers
from discord_agent_tools.auth import tier_rank


class PolicyError(Exception):
    pass


def _str_keys(value):
    """Discord ids written unquoted in YAML are integers; ids are always strings here."""
    if isinstance(value, dict):
        return {str(k): _str_keys(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_str_keys(v) for v in value]
    return value


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", coerce_numbers_to_str=True)


class OnboardingConfig(Model):
    mode: Literal["manual", "allowlist"] = "manual"
    allow: list[str] = Field(default_factory=list)   # servers activated on join
    deny: list[str] = Field(default_factory=list)    # servers the bot leaves at once
    auto_leave_after_h: float = 0                    # leave servers pending this long (0: never)
    notify_owners: bool = True
    max_tier: str | None = None                      # max tier of auto-activated servers


class DMConfig(Model):
    default_tier: str | None = None                  # None: ignore DMs from unlisted users
    users: dict[str, str] = Field(default_factory=dict)
    profiles: list[str] = Field(default_factory=lambda: ["quick"])


class PublishPolicy(Model):
    operator: str | None = None   # who confirms drafts from the terminal (default: first owner)


class PolicyFile(Model):
    owners: list[str] = Field(default_factory=list)
    onboarding: OnboardingConfig = Field(default_factory=OnboardingConfig)
    guild_defaults: dict = Field(default_factory=dict)
    allowed_models: dict[str, list[str]] = Field(default_factory=dict)
    limits: dict[str, dict] = Field(default_factory=dict)  # per tier: per_user_per_hour
    dm: DMConfig = Field(default_factory=DMConfig)
    guilds: dict[str, dict] = Field(default_factory=dict)  # file-managed servers
    publish: PublishPolicy = Field(default_factory=PublishPolicy)
    # Owner-approved cross-server reads: {from_guild: [guilds it may read]}.
    cross_guild_read: dict[str, list[str]] = Field(default_factory=dict)


@dataclass
class Policy:
    data: PolicyFile = field(default_factory=PolicyFile)
    source: str = ""
    # The Discord application's owner (or team members), filled in by the daemon after
    # login. They are the owners only while policy.yaml lists none.
    app_owners: frozenset[str] = frozenset()

    @classmethod
    def load(cls, path: Path) -> Policy:
        try:
            raw = yaml.safe_load(path.read_text()) or {}
            data = PolicyFile.model_validate(_str_keys(raw))
        except (yaml.YAMLError, ValueError) as error:
            raise PolicyError(f"{path}: {error}") from error
        policy = cls(data=data, source=str(path))
        policy.validate()
        return policy

    @classmethod
    def from_dict(cls, raw: dict) -> Policy:
        policy = cls(data=PolicyFile.model_validate(_str_keys(raw)))
        policy.validate()
        return policy

    def validate(self) -> None:
        known = set(tiers.names())
        used = [*self.data.dm.users.values(), self.data.dm.default_tier,
                self.data.onboarding.max_tier, *self.data.limits.keys(),
                *self.data.allowed_models.keys()]
        for entry in [self.data.guild_defaults, *self.data.guilds.values()]:
            used += [entry.get("max_tier"), entry.get("default_tier")]
            used += [(c or {}).get("tier") for c in (entry.get("channels") or {}).values()]
        for tier in used:
            if tier is not None and tier not in known:
                raise PolicyError(f"unknown tier {tier!r} in {self.source or 'policy'} "
                                  f"(configured: {', '.join(tiers.names())})")
        for entry in [self.data.guild_defaults, *self.data.guilds.values()]:
            GuildConfig.model_validate({k: v for k, v in entry.items() if k != "managed"})

    # -- owners -----------------------------------------------------------------

    @property
    def owners(self) -> set[str]:
        explicit = {str(o) for o in self.data.owners}
        return explicit or set(self.app_owners)

    @property
    def owners_source(self) -> str:
        """``policy`` (policy.yaml lists owners), ``application`` (fallback) or ``none``."""
        if self.data.owners:
            return "policy"
        return "application" if self.app_owners else "none"

    def is_owner(self, user_id: str | None) -> bool:
        return user_id is not None and str(user_id) in self.owners

    def operator(self) -> str | None:
        if self.data.publish.operator:
            return self.data.publish.operator
        if self.data.owners:
            return str(self.data.owners[0])
        return min(self.app_owners) if self.app_owners else None

    def file_guild(self, guild_id: str) -> dict | None:
        entry = self.data.guilds.get(str(guild_id))
        return None if entry is None else {k: v for k, v in entry.items() if k != "managed"}

    def per_user_per_hour(self, tier: str) -> int:
        return int((self.data.limits.get(tier) or {}).get("per_user_per_hour") or 0)


@dataclass(frozen=True)
class Place:
    """Where a message was posted, with the effective configuration that applies."""

    guild_id: str | None          # None: a direct message
    channel_id: str | None
    parent_id: str | None = None  # parent channel when the channel is a thread
    guild: GuildConfig | None = None
    status: str = "active"        # the server's onboarding status
    user_dm_tier: str | None = None  # DMs: the user's tier from the policy

    @property
    def is_dm(self) -> bool:
        return self.guild_id is None

    @property
    def channel(self) -> ChannelConfig:
        if self.guild is None:
            return ChannelConfig()
        for key in (self.channel_id, self.parent_id):
            if key is not None and str(key) in self.guild.channels:
                return self.guild.channels[str(key)]
        return ChannelConfig()

    @property
    def listed(self) -> bool:
        return self.guild is not None and any(
            k is not None and str(k) in self.guild.channels for k in (self.channel_id, self.parent_id))


def audience_tier(place: Place) -> str | None:
    """Tier of the place an answer will be read; None means the bot stays silent.

    A thread inherits its parent channel's entry. Unlisted channels of an active server
    take its ``default_tier`` (None: silent)."""
    if place.is_dm:
        return place.user_dm_tier
    if place.guild is None or place.status != "active":
        return None
    if place.channel.mode == "off" and place.channel.tier is None:
        return None
    if place.listed:
        return place.channel.tier or place.guild.default_tier
    return place.guild.default_tier


def channel_mode(place: Place) -> str:
    if place.is_dm:
        return "mention"
    return place.channel.mode or (place.guild.mode if place.guild else "mention")


def when_busy(place: Place) -> str:
    if place.guild is None:
        return "follow_up"
    return place.channel.when_busy or place.guild.when_busy


def profiles_allowed(policy: Policy, place: Place) -> list[str]:
    if place.is_dm:
        return list(policy.data.dm.profiles)
    if place.guild is None:
        return []
    return list(place.channel.profiles or place.guild.profiles)


def default_profile(policy: Policy, place: Place, fallback: str) -> str:
    allowed = profiles_allowed(policy, place)
    wanted = place.channel.default_profile or (place.guild.default_profile if place.guild else None)
    if wanted and wanted in allowed:
        return wanted
    return fallback if fallback in allowed or not allowed else allowed[0]


def is_guild_admin(policy: Policy, place: Place, user_id: str, role_ids: list[str] | None = None,
                   manage_guild: bool = False) -> bool:
    if policy.is_owner(user_id):
        return True
    if place.guild is None:
        return False
    admins = place.guild.admins
    if str(user_id) in {str(u) for u in admins.users}:
        return True
    if set(map(str, admins.roles)) & set(map(str, role_ids or [])):
        return True
    return admins.trust_manage_guild and manage_guild


def is_blocked(place: Place, role_ids: list[str] | None, role_names: list[str] | None) -> bool:
    if place.guild is None or not place.guild.blocked_roles:
        return False
    blocked = {str(r).lower() for r in place.guild.blocked_roles}
    return bool(blocked & {str(r).lower() for r in [*(role_ids or []), *(role_names or [])]})


def may_invoke(policy: Policy, place: Place, user_id: str, role_ids: list[str] | None = None,
               role_names: list[str] | None = None, *, invoke_default: str = "everyone",
               admin: bool = False) -> bool:
    """Who may ask the bot here (the tier itself still comes from the place).

    Owners always may; a blocked role never may (even server admins). DMs are already
    limited to listed users. A channel entry, else the server, may list ``allow_users``
    / ``allow_roles``; without a list the tier's ``invoke_default`` applies: everyone who
    can read the place, or admins only (``allow_everyone`` opts out)."""
    if policy.is_owner(user_id):
        return True
    if place.is_dm:
        return True
    if is_blocked(place, role_ids, role_names):
        return False
    if admin:
        return True
    channel, guild = place.channel, place.guild
    users = channel.allow_users if channel.allow_users is not None else (guild.allow_users if guild else [])
    roles = channel.allow_roles if channel.allow_roles is not None else (guild.allow_roles if guild else [])
    if users or roles:
        return str(user_id) in set(map(str, users)) or bool(set(map(str, roles))
                                                             & set(map(str, role_ids or [])))
    everyone = channel.allow_everyone if channel.allow_everyone is not None else (
        guild.allow_everyone if guild else False)
    return everyone or invoke_default == "everyone"


def readable_by_everyone_ok(place: Place) -> bool:
    return bool(place.channel.readable_by_everyone)


def may_post(session_tier: str, audience_tier: str | None) -> bool:
    """A session's content may be posted only where the audience tier is >= it."""
    return audience_tier is not None and tier_rank(session_tier) <= tier_rank(audience_tier)
