"""Admin slash commands: server registration and settings, models, schedules.

Every command goes through ``discord_agent.admin.service.AdminService`` with an actor
built from the member (owner, or admin of this server), so Discord, the admin API and
``lazydcagent`` share one implementation and one audit log.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import discord
from discord import app_commands

from discord_agent.admin.service import Actor, AdminError
from discord_agent.i18n import t
from discord_agent.profiles import THINKING
from discord_agent.scheduler import cron

if TYPE_CHECKING:
    from discord_agent.gateway.bot import AgentBot


def actor_for(bot: AgentBot, interaction: discord.Interaction, place) -> Actor | None:
    user = str(interaction.user.id)
    if bot.daemon.policy.is_owner(user):
        return Actor("owner", user)
    if place.guild_id and bot.is_admin(interaction, place):
        return Actor("guild_admin", user, frozenset({place.guild_id}))
    return None


def register_admin_commands(bot: AgentBot) -> None:
    tree = bot.tree
    daemon = bot.daemon
    locale = daemon.config.locale
    tier_choices = [app_commands.Choice(name=n, value=n) for n in daemon.config.tier_names]
    profile_choices = [app_commands.Choice(name=p, value=p) for p in daemon.config.profiles]
    thinking_choices = [app_commands.Choice(name=v, value=v) for v in THINKING]
    mode_choices = [app_commands.Choice(name=m, value=m) for m in ("thread", "mention", "off")]
    busy_choices = [app_commands.Choice(name=m, value=m) for m in ("follow_up", "steer", "interrupt")]
    bot.actor = lambda interaction, place: actor_for(bot, interaction, place)  # type: ignore[attr-defined]

    async def send(interaction: discord.Interaction, text: str) -> None:
        text = text[:1990]
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    async def guard(interaction: discord.Interaction, owner: bool = False):
        place = bot.place_of(interaction.channel, str(interaction.user.id))
        actor = actor_for(bot, interaction, place)
        if actor is None or (owner and not actor.owner):
            await send(interaction, t("reply.owner_only" if owner else "reply.admin_only",
                                      bot.locale_of(place)))
            return None, place
        return actor, place

    def block(data: object) -> str:
        return "```json\n" + json.dumps(data, ensure_ascii=False, indent=1, default=str)[:1900] + "\n```"

    # -- /agent ----------------------------------------------------------------------

    agent = app_commands.Group(name="agent", description=t("cmd.agent", locale))
    guild_group = app_commands.Group(name="guild", description="This server", parent=agent)
    channel_group = app_commands.Group(name="channel", description="This channel", parent=agent)

    @guild_group.command(name="register", description="Enable the bot in this server (owners)")
    @app_commands.choices(max_tier=tier_choices, default_tier=tier_choices)
    async def guild_register(interaction: discord.Interaction,
                             max_tier: app_commands.Choice[str] | None = None,
                             default_tier: app_commands.Choice[str] | None = None) -> None:
        actor, place = await guard(interaction, owner=True)
        if actor is None or place.guild_id is None:
            return
        try:
            name = interaction.guild.name if interaction.guild else None
            daemon.store.upsert_guild(place.guild_id, name=name)
            view = bot.admin.guild_register(actor, place.guild_id,
                                            max_tier.value if max_tier else None)
            if default_tier:
                view = bot.admin.guild_patch(actor, place.guild_id,
                                             {"default_tier": default_tier.value})
        except AdminError as error:
            await send(interaction, f"⚠️ {error}")
            return
        await send(interaction, block(view))

    @guild_group.command(name="show", description="Effective settings of this server")
    async def guild_show(interaction: discord.Interaction) -> None:
        actor, place = await guard(interaction)
        if actor is None or place.guild_id is None:
            return
        try:
            data = bot.admin.guild_effective(actor, place.guild_id)
        except AdminError as error:
            await send(interaction, f"⚠️ {error}")
            return
        await send(interaction, block(data))

    @guild_group.command(name="set", description="Change a server setting (JSON value)")
    @app_commands.describe(key="dotted key, e.g. limits.daily_prompts or scheduler.enabled",
                           value="JSON value, e.g. 200, true, \"thread\", [\"quick\"]")
    async def guild_set(interaction: discord.Interaction, key: str, value: str) -> None:
        actor, place = await guard(interaction)
        if actor is None or place.guild_id is None:
            return
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            parsed = value
        patch: dict = {}
        cursor = patch
        parts = key.split(".")
        for part in parts[:-1]:
            cursor = cursor.setdefault(part, {})
        cursor[parts[-1]] = parsed
        try:
            view = bot.admin.guild_patch(actor, place.guild_id, patch)
        except AdminError as error:
            await send(interaction, f"⚠️ {error}")
            return
        await send(interaction, block({"overlay": view["overlay"], "warnings": view["warnings"]}))

    @guild_group.command(name="block", description="Silence the bot in this server (owners)")
    async def guild_block(interaction: discord.Interaction) -> None:
        actor, place = await guard(interaction, owner=True)
        if actor is None or place.guild_id is None:
            return
        bot.admin.guild_set_status(actor, place.guild_id, "blocked")
        await send(interaction, t("reply.done", bot.locale_of(place)))

    @channel_group.command(name="set", description="Tier, mode and options of this channel")
    @app_commands.choices(tier=tier_choices, mode=mode_choices, when_busy=busy_choices)
    async def channel_set(interaction: discord.Interaction,
                          tier: app_commands.Choice[str] | None = None,
                          mode: app_commands.Choice[str] | None = None,
                          when_busy: app_commands.Choice[str] | None = None,
                          workspace: str | None = None, clear: bool = False) -> None:
        actor, place = await guard(interaction)
        if actor is None or place.guild_id is None:
            return
        channel = interaction.channel
        channel_id = str(getattr(channel, "parent_id", None) or channel.id) \
            if isinstance(channel, discord.Thread) else str(channel.id)
        if workspace and workspace not in daemon.config.workspaces:
            await send(interaction, f"⚠️ unknown workspace {workspace!r}")
            return
        if workspace and not actor.owner:
            await send(interaction, t("reply.owner_only", bot.locale_of(place)))
            return
        entry = {"tier": tier.value if tier else None, "mode": mode.value if mode else None,
                 "when_busy": when_busy.value if when_busy else None, "workspace": workspace}
        entry = {k: v for k, v in entry.items() if v is not None}
        try:
            if clear:
                row = daemon.store.guild(place.guild_id) or {"config": {}}
                overlay = dict(row["config"])
                channels = dict(overlay.get("channels") or {})
                channels.pop(channel_id, None)
                overlay["channels"] = channels
                daemon.store.set_guild_config(place.guild_id, overlay)
                daemon.registry.invalidate(place.guild_id)
                view = bot.admin.guild(actor, place.guild_id)
            else:
                view = bot.admin.guild_patch(actor, place.guild_id, {"channels": {channel_id: entry}})
        except AdminError as error:
            await send(interaction, f"⚠️ {error}")
            return
        await send(interaction, block({"channel": channel_id, "entry": entry,
                                       "warnings": view["warnings"]}))

    tree.add_command(agent)

    # -- /model --------------------------------------------------------------------------

    model = app_commands.Group(name="model", description=t("cmd.model", locale))

    def model_table(data: dict) -> str:
        rows = [f"{r['tier']:8} {r['profile']:9} {r.get('model', r.get('error'))} "
                f"({r.get('thinking', '')}){' *' if r.get('overridden') else ''}"
                for r in data["models"]]
        return "```\n" + "\n".join(rows) + "\n```"

    @model.command(name="show", description="Models per tier and profile (owners)")
    async def model_show(interaction: discord.Interaction) -> None:
        actor, _ = await guard(interaction, owner=True)
        if actor is not None:
            await send(interaction, model_table(bot.admin.models(actor)))

    @model.command(name="set", description="Override a tier/profile model (owners)")
    @app_commands.choices(tier=tier_choices, profile=profile_choices, thinking=thinking_choices)
    async def model_set(interaction: discord.Interaction, tier: app_commands.Choice[str],
                        profile: app_commands.Choice[str], model: str,
                        thinking: app_commands.Choice[str] | None = None) -> None:
        actor, _ = await guard(interaction, owner=True)
        if actor is None:
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            data = await bot.admin.model_override(actor, tier.value, profile.value, model,
                                                  thinking.value if thinking else None)
        except AdminError as error:
            await send(interaction, f"⚠️ {error}")
            return
        await send(interaction, model_table(data))

    @model.command(name="reset", description="Remove a model override (owners)")
    @app_commands.choices(tier=tier_choices, profile=profile_choices)
    async def model_reset(interaction: discord.Interaction, tier: app_commands.Choice[str],
                          profile: app_commands.Choice[str]) -> None:
        actor, _ = await guard(interaction, owner=True)
        if actor is None:
            return
        data = await bot.admin.model_override(actor, tier.value, profile.value, None)
        await send(interaction, model_table(data))

    tree.add_command(model)

    # -- /schedule -----------------------------------------------------------------------

    schedule = app_commands.Group(name="schedule", description=t("cmd.schedule", locale))
    kind_choices = [app_commands.Choice(name=k, value=k) for k in cron.KINDS]

    @schedule.command(name="add", description="Schedule a prompt or reminder in this channel")
    @app_commands.choices(kind=kind_choices, profile=profile_choices)
    @app_commands.describe(spec="cron '0 9 * * 1-5', interval '2h', once '2026-12-03 09:00' / 'in 2h'",
                           tz="IANA time zone, e.g. Asia/Taipei")
    async def schedule_add(interaction: discord.Interaction, kind: app_commands.Choice[str],
                           spec: str, prompt: str, name: str | None = None, tz: str | None = None,
                           profile: app_commands.Choice[str] | None = None,
                           new_thread: bool = False) -> None:
        actor, place = await guard(interaction)
        if actor is None:
            return
        channel = interaction.channel
        parent = getattr(channel, "parent", None)
        try:
            job = bot.scheduler.create(
                created_by=str(interaction.user.id), guild_id=place.guild_id,
                channel_id=str(parent.id if parent else channel.id), kind=kind.value, spec=spec,
                prompt=prompt, name=name, tz=tz, profile=profile.value if profile else None,
                via="slash", delivery="new_thread" if new_thread else "channel", is_admin=True)
        except Exception as error:  # noqa: BLE001 - JobError carries the reason
            await send(interaction, f"⚠️ {error}")
            return
        await send(interaction, t("schedule.created", bot.locale_of(place), id=job["id"],
                                  next=cron.describe(job["next_run_at"], job["tz"])))

    @schedule.command(name="list", description="Scheduled tasks of this server")
    async def schedule_list(interaction: discord.Interaction) -> None:
        actor, place = await guard(interaction)
        if actor is None:
            return
        jobs = bot.admin.jobs(actor, place.guild_id) if place.guild_id else []
        if not jobs:
            await send(interaction, t("schedule.nothing", bot.locale_of(place)))
            return
        lines = [f"`{j['id']}` {j['status']:7} {j['kind']:9} `{j['spec']}` → <#{j['channel_id']}> "
                 f"next {cron.describe(j['next_run_at'], j['tz'])} · {j['name']}" for j in jobs]
        await send(interaction, "\n".join(lines))

    async def job_action(interaction: discord.Interaction, job_id: str, action: str) -> None:
        actor, place = await guard(interaction)
        if actor is None:
            return
        try:
            if action == "delete":
                result = bot.admin.job_delete(actor, job_id.strip())
            elif action == "run":
                result = await bot.admin.job_run_now(actor, job_id.strip())
            elif action == "history":
                runs = bot.admin.job_runs(actor, job_id.strip(), 10)
                await send(interaction, "\n".join(
                    f"{cron.describe(r['scheduled_for'], 'UTC')} {r['outcome'] or 'running'} "
                    f"{r['error'] or ''}" for r in runs) or "-")
                return
            else:
                result = bot.admin.job_status(actor, job_id.strip(), action)
        except AdminError as error:
            await send(interaction, f"⚠️ {error}")
            return
        await send(interaction, block(result))

    @schedule.command(name="pause", description="Pause a scheduled task")
    async def schedule_pause(interaction: discord.Interaction, job_id: str) -> None:
        await job_action(interaction, job_id, "paused")

    @schedule.command(name="resume", description="Resume a scheduled task")
    async def schedule_resume(interaction: discord.Interaction, job_id: str) -> None:
        await job_action(interaction, job_id, "active")

    @schedule.command(name="delete", description="Delete a scheduled task")
    async def schedule_delete(interaction: discord.Interaction, job_id: str) -> None:
        await job_action(interaction, job_id, "delete")

    @schedule.command(name="run", description="Run a scheduled task now")
    async def schedule_run(interaction: discord.Interaction, job_id: str) -> None:
        await job_action(interaction, job_id, "run")

    @schedule.command(name="history", description="Recent runs of a scheduled task")
    async def schedule_history(interaction: discord.Interaction, job_id: str) -> None:
        await job_action(interaction, job_id, "history")

    tree.add_command(schedule)
