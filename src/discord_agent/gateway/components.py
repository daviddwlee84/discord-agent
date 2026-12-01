"""Persistent buttons: they survive restarts because their state is in the custom id.

Custom ids start with ``dagent:`` and carry the session, draft or job id.
"""

from __future__ import annotations

import re
from typing import Any

import discord

from discord_agent.i18n import t


class StopButton(discord.ui.DynamicItem[discord.ui.Button], template=r"dagent:stop:(?P<sid>[\w-]+)"):
    def __init__(self, session_id: str, locale: str | None = None):
        super().__init__(discord.ui.Button(label=t("button.stop", locale), emoji="⏹️",
                                           style=discord.ButtonStyle.secondary,
                                           custom_id=f"dagent:stop:{session_id}"))
        self.session_id = session_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item,
                             match: re.Match[str], /) -> StopButton:
        return cls(match["sid"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.client.on_stop(interaction, self.session_id)  # type: ignore[attr-defined]


class ThreadButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"dagent:thread:(?P<sid>[\w-]+)"):
    """Move an in-place conversation into its own thread."""

    def __init__(self, session_id: str, locale: str | None = None):
        super().__init__(discord.ui.Button(label=t("button.open_thread", locale), emoji="🧵",
                                           style=discord.ButtonStyle.primary,
                                           custom_id=f"dagent:thread:{session_id}"))
        self.session_id = session_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item,
                             match: re.Match[str], /) -> ThreadButton:
        return cls(match["sid"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.client.on_thread_button(interaction, self.session_id)  # type: ignore[attr-defined]


class DraftButton(discord.ui.DynamicItem[discord.ui.Button],
                  template=r"dagent:draft:(?P<action>send|cancel):(?P<id>[\w-]+)"):
    """Send / Cancel on a draft's DM confirmation card (discord_agent.publish)."""

    def __init__(self, action: str, draft_id: str):
        super().__init__(discord.ui.Button(label=t("button.send" if action == "send" else "button.cancel"),
                                           custom_id=f"dagent:draft:{action}:{draft_id}"))
        self.action, self.draft_id = action, draft_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item,
                             match: re.Match[str], /) -> DraftButton:
        return cls(match["action"], match["id"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.client.on_draft(interaction, self.action, self.draft_id)  # type: ignore[attr-defined]


class JobButton(discord.ui.DynamicItem[discord.ui.Button],
                template=r"dagent:job:(?P<action>confirm|cancel):(?P<id>[\w-]+)"):
    """Confirm / Cancel on a proposed schedule (schedule_propose)."""

    def __init__(self, action: str, job_id: str, locale: str | None = None):
        label = t("button.confirm" if action == "confirm" else "button.cancel", locale)
        style = discord.ButtonStyle.success if action == "confirm" else discord.ButtonStyle.secondary
        super().__init__(discord.ui.Button(label=label, style=style,
                                           custom_id=f"dagent:job:{action}:{job_id}"))
        self.action, self.job_id = action, job_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item,
                             match: re.Match[str], /) -> JobButton:
        return cls(match["action"], match["id"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.client.on_job_button(interaction, self.action, self.job_id)  # type: ignore[attr-defined]


ALL = (StopButton, ThreadButton, DraftButton, JobButton)


def view(*items: Any) -> discord.ui.View:
    out = discord.ui.View(timeout=None)
    for item in items:
        out.add_item(item)
    return out
