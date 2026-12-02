"""Slash commands for everyone (permissions are checked per place)."""

from __future__ import annotations

import contextlib
import time
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands

from discord_agent import policy as pol
from discord_agent import titles
from discord_agent.i18n import t
from discord_agent.memory_client import MemoryClientError
from discord_agent.memory_client import call as memory_call
from discord_agent.router import Route
from discord_agent.scheduler import cron
from discord_agent.scheduler.runner import JobError

if TYPE_CHECKING:
    from discord_agent.gateway.bot import AgentBot

THREAD_ARCHIVE_MIN = 1440


def register_commands(bot: AgentBot) -> None:
    tree = bot.tree
    daemon = bot.daemon
    locale = daemon.config.locale
    profile_choices = [app_commands.Choice(name=p, value=p) for p in daemon.config.profiles]

    def loc(interaction: discord.Interaction) -> str:
        return bot.locale_of(bot.place_of(interaction.channel, str(interaction.user.id)))

    async def reply(interaction: discord.Interaction, key: str, **values: Any) -> None:
        text = t(key, loc(interaction), **values)
        if interaction.response.is_done():
            await interaction.followup.send(text[:2000], ephemeral=True)
        else:
            await interaction.response.send_message(text[:2000], ephemeral=True)

    def thread_session(interaction: discord.Interaction):
        channel = interaction.channel
        if not isinstance(channel, discord.Thread):
            return None
        return daemon.store.session_for_thread(str(channel.id))

    async def bound(interaction: discord.Interaction):
        """The session of this thread, if the user may act on it here."""
        session = thread_session(interaction)
        if session is None:
            await reply(interaction, "reply.not_thread")
            return None
        event = bot.incoming("message", user=interaction.user, channel=interaction.channel)
        decision = bot.decide(event)
        if decision.action != "prompt":
            await bot.refuse(None, decision, event.place, interaction=interaction)
            return None
        return session

    # -- starting conversations ----------------------------------------------------

    async def start(interaction: discord.Interaction, kind: str, prompt: str,
                    profile: str | None = None, files: list[Any] | None = None) -> None:
        event = bot.incoming(kind, user=interaction.user, channel=interaction.channel,
                             profile=profile)
        decision = bot.decide(event)
        if decision.action != "prompt":
            await bot.refuse(None, decision, event.place, interaction=interaction)
            return
        user = interaction.user
        await interaction.response.send_message(f"**{user.display_name}**: {prompt}"[:1900])
        echo = await interaction.original_response()
        channel = interaction.channel
        if decision.new_thread:
            try:
                thread = await echo.create_thread(name=titles.provisional(prompt, daemon.config),
                                                  auto_archive_duration=THREAD_ARCHIVE_MIN)
            except discord.HTTPException as error:
                await interaction.followup.send(t("reply.error", loc(interaction),
                                                  error=error.text or error), ephemeral=True)
                return
            session = bot.start_session(decision, event.place, user=user, channel=channel,
                                        title=prompt, thread_id=str(thread.id))
            bot.link(echo.id, session.id)
            bot._spawn(bot.retitle(thread, session, prompt))
            await bot.run_turn(decision, channel=thread, reply_to=None, user=user, place=event.place,
                          text=prompt, files=files, session=session)
            return
        await bot.run_turn(decision, channel=channel, reply_to=echo, user=user, place=event.place,
                      text=prompt, files=files)

    @tree.command(name="new", description=t("cmd.new", locale))
    @app_commands.describe(prompt=t("cmd.new.prompt", locale), profile=t("cmd.new.profile", locale))
    @app_commands.choices(profile=profile_choices)
    async def new(interaction: discord.Interaction, prompt: str,
                  profile: app_commands.Choice[str] | None = None,
                  file: discord.Attachment | None = None) -> None:
        await start(interaction, "new", prompt, profile.value if profile else None,
                    [file] if file else None)

    @tree.command(name="ask", description=t("cmd.ask", locale))
    @app_commands.describe(prompt=t("cmd.new.prompt", locale))
    async def ask(interaction: discord.Interaction, prompt: str) -> None:
        session = thread_session(interaction)
        if session is not None:  # inside a conversation thread: same as writing there
            event = bot.incoming("ask", user=interaction.user, channel=interaction.channel)
            decision = bot.decide(event)
            if decision.action != "prompt":
                await bot.refuse(None, decision, event.place, interaction=interaction)
                return
            await interaction.response.send_message(
                f"**{interaction.user.display_name}**: {prompt}"[:1900])
            await bot.run_turn(decision, channel=interaction.channel, reply_to=None,
                          user=interaction.user, place=event.place, text=prompt)
            return
        await start(interaction, "ask", prompt)

    @tree.context_menu(name=t("cmd.menu.analyze", locale))
    async def analyze(interaction: discord.Interaction, target: discord.Message) -> None:
        event = bot.incoming("menu", user=interaction.user, channel=interaction.channel)
        decision = bot.decide(event)
        if decision.action != "prompt":
            await bot.refuse(None, decision, event.place, interaction=interaction)
            return
        await interaction.response.send_message("…", ephemeral=True)
        quoted = "\n".join(f"> {line}" for line in target.content.splitlines()) or "> (no text)"
        text = f"Look at this message by {target.author.display_name}:\n{quoted}"
        await bot.run_turn(decision, channel=interaction.channel, reply_to=target, user=interaction.user,
                      place=event.place, text=text, files=list(target.attachments))

    # -- controlling a conversation -------------------------------------------------------

    @tree.command(name="stop", description=t("cmd.stop", locale))
    async def stop(interaction: discord.Interaction) -> None:
        session = await bound(interaction)
        if session is None:
            return
        stopped = await daemon.backend.abort(session.id)
        bot.record("stop", session=session.id, user=str(interaction.user.id), stopped=stopped)
        await reply(interaction, "reply.stopping" if stopped else "reply.nothing_running")

    @tree.command(name="queue", description=t("cmd.queue", locale))
    async def queue(interaction: discord.Interaction, message: str) -> None:
        session = await bound(interaction)
        if session is None:
            return
        event = bot.incoming("message", user=interaction.user, channel=interaction.channel)
        decision = bot.decide(event)
        await interaction.response.send_message(
            f"**{interaction.user.display_name}** (queued): {message}"[:1900])
        await bot.run_turn(decision, channel=interaction.channel, reply_to=None, user=interaction.user,
                      place=event.place, text=message, session=session, when_busy="follow_up")

    @tree.command(name="clear-queue", description=t("cmd.clear_queue", locale))
    async def clear_queue(interaction: discord.Interaction) -> None:
        session = await bound(interaction)
        if session is None:
            return
        worker = daemon.backend.get(session.id)
        if worker is not None:
            await worker.clear_queue()
        await reply(interaction, "reply.queue_cleared")

    async def fork_into_thread(interaction: discord.Interaction, prompt: str | None,
                               name_key: str) -> None:
        source = await bound(interaction)
        if source is None:
            return
        parent = getattr(interaction.channel, "parent", None)
        if parent is None or not isinstance(parent, discord.TextChannel):
            await reply(interaction, "router.cannot_thread")
            return
        place = bot.place_of(parent, str(interaction.user.id))
        audience = pol.audience_tier(place)
        if audience is None or not pol.may_post(source.tier, audience):
            await reply(interaction, "router.more_private")
            return
        title = prompt or source.title or "fork"
        await interaction.response.send_message(f"🧵 {title}"[:1900])
        try:
            thread = await parent.create_thread(
                name=titles.provisional(t(name_key, loc(interaction), title=title)
                                        if prompt else title, daemon.config),
                type=discord.ChannelType.public_thread, auto_archive_duration=THREAD_ARCHIVE_MIN)
        except discord.HTTPException as error:
            await interaction.followup.send(t("reply.error", loc(interaction),
                                              error=error.text or error), ephemeral=True)
            return
        decision = Route("prompt", audience=audience, tier=source.tier, profile=source.profile)
        session = bot.start_session(decision, place, user=interaction.user, channel=parent,
                                    title=title, thread_id=str(thread.id), forked_from=source.id)
        await thread.send(t("thread.forked", loc(interaction),
                            link=interaction.channel.mention))  # type: ignore[union-attr]
        if prompt:
            await bot.run_turn(decision, channel=thread, reply_to=None, user=interaction.user,
                          place=place, text=prompt, session=session)

    @tree.command(name="btw", description=t("cmd.btw", locale))
    async def btw(interaction: discord.Interaction, prompt: str) -> None:
        await fork_into_thread(interaction, prompt, "thread.btw")

    @tree.command(name="fork", description=t("cmd.fork", locale))
    async def fork(interaction: discord.Interaction) -> None:
        await fork_into_thread(interaction, None, "thread.btw")

    @tree.command(name="compact", description=t("cmd.compact", locale))
    async def compact(interaction: discord.Interaction) -> None:
        session = await bound(interaction)
        if session is None:
            return
        worker = daemon.backend.get(session.id)
        if worker is None or worker.busy:
            await reply(interaction, "reply.nothing_running")
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            data = await worker.compact()
        except Exception as error:  # noqa: BLE001 - Pi refuses while running
            await reply(interaction, "reply.error", error=error)
            return
        await reply(interaction, "reply.compacted", before=data.get("tokensBefore", "?"),
                    after=data.get("estimatedTokensAfter", "?"))

    @tree.command(name="profile", description=t("cmd.profile", locale))
    @app_commands.choices(profile=profile_choices)
    async def profile_cmd(interaction: discord.Interaction, profile: app_commands.Choice[str]) -> None:
        session = await bound(interaction)
        if session is None:
            return
        place = bot.place_of(interaction.channel, str(interaction.user.id))
        if profile.value not in pol.profiles_allowed(daemon.policy, place):
            await reply(interaction, "router.profile_not_allowed", profile=profile.value)
            return
        daemon.store.set_profile(session.id, profile.value)
        bot.record("profile", session=session.id, profile=profile.value)
        await reply(interaction, "reply.profile_set", profile=profile.value)

    @tree.command(name="context", description=t("cmd.context", locale))
    async def context(interaction: discord.Interaction) -> None:
        session = await bound(interaction)
        if session is None:
            return
        worker = daemon.backend.get(session.id)
        if worker is None:
            await reply(interaction, "reply.nothing_running")
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            stats = await worker.stats()
        except Exception as error:  # noqa: BLE001
            await reply(interaction, "reply.error", error=error)
            return
        usage = stats.get("contextUsage") or {}
        ctx = (f"{usage.get('tokens')}/{usage.get('contextWindow')} ({usage.get('percent')}%)"
               if usage else "?")
        await reply(interaction, "reply.context", tokens=(stats.get("tokens") or {}).get("total"),
                    cost=f"{stats.get('cost', 0):.4f}", context=ctx)

    @tree.command(name="session", description=t("cmd.session", locale))
    async def session_cmd(interaction: discord.Interaction) -> None:
        session = await bound(interaction)
        if session is None:
            return
        worker = daemon.backend.get(session.id)
        state = "none" if worker is None else ("busy" if worker.busy else "idle")
        extra = f" · workspace {session.workspace}" if session.workspace else ""
        await interaction.response.send_message(
            f"session `{session.id}` · {session.tier} · {session.profile} · worker {state}{extra}"
            + (f"\nforked from `{session.forked_from}`" if session.forked_from else ""),
            ephemeral=True)

    @tree.command(name="resume", description=t("cmd.resume", locale))
    async def resume(interaction: discord.Interaction, session_id: str) -> None:
        old = daemon.store.session(session_id.strip())
        place = bot.place_of(interaction.channel, str(interaction.user.id))
        if old is None or old.guild_id != place.guild_id:
            await reply(interaction, "reply.no_session")
            return
        if str(interaction.user.id) != old.created_by and not bot.is_admin(interaction, place):
            await reply(interaction, "reply.admin_only")
            return
        audience = pol.audience_tier(place)
        if audience is None or not pol.may_post(old.tier, audience) or \
                not isinstance(interaction.channel, discord.TextChannel):
            await reply(interaction, "router.more_private")
            return
        await daemon.backend.release(old.id)
        await interaction.response.send_message(f"↩️ `{old.id}` {old.title or ''}"[:1900])
        echo = await interaction.original_response()
        thread = await echo.create_thread(name=titles.provisional(old.title or old.id, daemon.config),
                                          auto_archive_duration=THREAD_ARCHIVE_MIN)
        previous = old.thread_id
        daemon.store.move_thread(old.id, str(thread.id))
        if previous:
            with contextlib.suppress(discord.HTTPException):
                prev = bot.get_channel(int(previous)) or await bot.fetch_channel(int(previous))
                await prev.send(t("thread.moved", loc(interaction), link=thread.mention))
        await thread.send(t("thread.resumed", loc(interaction), session=old.id))
        daemon.store.audit(f"user:{interaction.user.id}", "session.resume", guild_id=old.guild_id,
                           target=old.id)

    @tree.command(name="archive", description=t("cmd.archive", locale))
    async def archive(interaction: discord.Interaction) -> None:
        session = await bound(interaction)
        if session is None:
            return
        await daemon.backend.release(session.id)
        daemon.store.set_status(session.id, "archived")
        await reply(interaction, "reply.archived")
        with contextlib.suppress(discord.HTTPException):
            await interaction.channel.edit(archived=True)  # type: ignore[union-attr]

    @tree.command(name="status", description=t("cmd.status", locale))
    async def status(interaction: discord.Interaction) -> None:
        place = bot.place_of(interaction.channel, str(interaction.user.id))
        admin = bot.is_admin(interaction, place)
        if pol.audience_tier(place) is None and not admin:
            await reply(interaction, "router.not_enabled")
            return
        info = bot.admin.status()
        lines = [t("status.header", loc(interaction), name=info["name"], build=info["build"],
                   hours=f"{info['uptime_s'] / 3600:.1f}",
                   latency=f"{info['discord']['latency_ms']} ms"),
                 f"workers {info['workers']['live']}/{info['workers']['max']} "
                 f"({info['workers']['busy']} busy) · jobs {info['jobs']['active']}"]
        if place.guild_id:
            used = daemon.store.usage_since(time.time() - 86400, guild_id=place.guild_id)
            lines.append(f"today: {used['sessions']} conversations · ${used['cost']:.2f}")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    # -- memory --------------------------------------------------------------------------

    memory = app_commands.Group(name="memory", description=t("cmd.memory", locale))
    scope_choices = [app_commands.Choice(name="channel", value="channel"),
                     app_commands.Choice(name="server", value="server")]
    kind_choices = [app_commands.Choice(name=k, value=k)
                    for k in ("preference", "fact", "decision", "note")]

    def memory_place(interaction: discord.Interaction):
        event = bot.incoming("ask", user=interaction.user, channel=interaction.channel)
        decision = bot.decide(event)
        channel = interaction.channel
        parent = getattr(channel, "parent", None)
        scope = {"surface": "discord", "guild": event.place.guild_id,
                 "channel": str(parent.id) if parent else event.place.channel_id,
                 "label": f"{channel.guild.name} #{(parent or channel).name}"
                 if getattr(channel, "guild", None) else "DM"}
        if event.place.guild and event.place.guild.memory.read_global:
            scope["memory_global"] = "1"
        return decision, event.place, scope

    @memory.command(name="add", description=t("cmd.memory", locale))
    @app_commands.choices(scope=scope_choices, kind=kind_choices)
    async def memory_add(interaction: discord.Interaction, text: str,
                         scope: app_commands.Choice[str] | None = None,
                         kind: app_commands.Choice[str] | None = None) -> None:
        decision, place, where = memory_place(interaction)
        if decision.action != "prompt" or decision.audience is None:
            await bot.refuse(None, decision, place, interaction=interaction)
            return
        if place.guild and not place.guild.memory.enabled:
            await reply(interaction, "router.not_enabled")
            return
        scope_value = scope.value if scope else "channel"
        if scope_value == "server" and not bot.is_admin(interaction, place):
            await reply(interaction, "reply.admin_only")
            return
        await interaction.response.defer(thinking=True)
        try:
            note = await memory_call("memory_add_as", {
                "text": text, "author": str(interaction.user.id), "scope": scope_value,
                "kind": kind.value if kind else "note"}, tier=decision.audience, scope=where)
        except MemoryClientError as error:
            await interaction.followup.send(t("reply.error", loc(interaction), error=error),
                                            ephemeral=True)
            return
        await daemon.release_place(where["guild"], where["channel"], scope_value)
        bot.record("memory_add", note=note.get("id"), scope=scope_value, user=str(interaction.user.id))
        await interaction.followup.send(f"📝 {note.get('text')}\n-# {note.get('id')} · "
                                        f"{note.get('kind')} · {scope_value}")

    @memory.command(name="list", description=t("cmd.memory", locale))
    async def memory_list(interaction: discord.Interaction) -> None:
        decision, place, where = memory_place(interaction)
        if decision.action != "prompt" or decision.audience is None:
            await bot.refuse(None, decision, place, interaction=interaction)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            data = await memory_call("memory_list", {"limit": 50}, tier=decision.audience, scope=where)
        except MemoryClientError as error:
            await interaction.followup.send(t("reply.error", loc(interaction), error=error),
                                            ephemeral=True)
            return
        lines = [f"`{n['id']}` [{n['kind']} · {n['where']}] {n['text']} -# {n['date']} {n['via']}"
                 for n in data.get("notes") or []] or [t("memory.none", loc(interaction))]
        await interaction.followup.send("\n".join(lines)[:1950], ephemeral=True)

    @memory.command(name="search", description=t("cmd.memory", locale))
    async def memory_search(interaction: discord.Interaction, query: str) -> None:
        decision, place, where = memory_place(interaction)
        if decision.action != "prompt" or decision.audience is None:
            await bot.refuse(None, decision, place, interaction=interaction)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            data = await memory_call("memory_search", {"query": query}, tier=decision.audience,
                                     scope=where)
        except MemoryClientError as error:
            await interaction.followup.send(t("reply.error", loc(interaction), error=error),
                                            ephemeral=True)
            return
        lines = [f"`{n['id']}` [{n['kind']} · {n['where']}] {n['text']}"
                 for n in data.get("notes") or []] or [t("memory.none", loc(interaction))]
        await interaction.followup.send("\n".join(lines)[:1950], ephemeral=True)

    @memory.command(name="remove", description=t("cmd.memory", locale))
    async def memory_remove(interaction: discord.Interaction, note_id: str) -> None:
        place = bot.place_of(interaction.channel, str(interaction.user.id))
        if not bot.is_admin(interaction, place):
            await reply(interaction, "reply.admin_only")
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await bot.admin.memory_delete(bot.actor(interaction, place), note_id.strip(),
                                          place.guild_id)
        except Exception as error:  # noqa: BLE001 - AdminError and network errors
            await reply(interaction, "reply.error", error=error)
            return
        await daemon.release_place(place.guild_id, None, "server")
        await reply(interaction, "reply.done")

    tree.add_command(memory)

    # -- reminders (no model) -------------------------------------------------------------

    @tree.command(name="remind", description=t("cmd.remind", locale))
    @app_commands.describe(when="'in 2h', '2026-12-03 09:00' or a cron expression")
    async def remind(interaction: discord.Interaction, when: str, text: str) -> None:
        place = bot.place_of(interaction.channel, str(interaction.user.id))
        channel = interaction.channel
        parent = getattr(channel, "parent", None)
        try:
            job = bot.scheduler.create(
                created_by=str(interaction.user.id), guild_id=place.guild_id,
                channel_id=str(channel.id), parent_id=str(parent.id) if parent else None,
                kind="remind", spec=when, prompt=text, via="slash",
                is_admin=bot.is_admin(interaction, place),
                delivery="thread_here" if parent else "channel")
        except JobError as error:
            await reply(interaction, "reply.error", error=error)
            return
        await reply(interaction, "schedule.created", id=job["id"],
                    next=cron.describe(job["next_run_at"], job["tz"]))
