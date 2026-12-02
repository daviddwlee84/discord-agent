"""Discord application commands: discord-check, discord-profile, discord-mcp."""

from __future__ import annotations

import asyncio
import dataclasses
import os
import sys
from typing import Annotated

import tyro

from discord_agent.cli._common import TOKEN_REJECTED, discord_token, image, load


@dataclasses.dataclass(frozen=True)
class DiscordCheck:
    """Verify the bot token and application settings; print the invite link."""

    fix: bool = False
    """Turn the message content intent on and remove leftover server commands."""

    def run(self) -> int:
        return asyncio.run(_discord_check(fix=self.fix))


@dataclasses.dataclass(frozen=True)
class DiscordProfile:
    """Show or change the bot's name, avatar, banner and About Me.

    Images are file paths (PNG, JPEG, GIF, WebP); pass `none` to remove one. Discord
    rate-limits username and avatar changes (a few per hour). Per-server options need
    --guild.
    """

    name: Annotated[str | None, tyro.conf.arg(metavar="NAME")] = None
    """Bot username (global)."""
    avatar: Annotated[str | None, tyro.conf.arg(metavar="IMAGE")] = None
    """Bot avatar image (global)."""
    banner: Annotated[str | None, tyro.conf.arg(metavar="IMAGE")] = None
    """Profile banner image (global)."""
    description: Annotated[str | None, tyro.conf.arg(metavar="TEXT")] = None
    """The application description, shown as the bot's About Me."""
    app_icon: Annotated[str | None, tyro.conf.arg(metavar="IMAGE")] = None
    """The application icon image."""
    guild: Annotated[str | None, tyro.conf.arg(metavar="ID")] = None
    """Server id for the per-server options below."""
    nick: Annotated[str | None, tyro.conf.arg(metavar="NAME")] = None
    """Nickname in --guild ('' removes it)."""
    guild_avatar: Annotated[str | None, tyro.conf.arg(metavar="IMAGE")] = None
    """Avatar image in --guild only."""
    guild_banner: Annotated[str | None, tyro.conf.arg(metavar="IMAGE")] = None
    """Banner image in --guild only."""
    guild_bio: Annotated[str | None, tyro.conf.arg(metavar="TEXT")] = None
    """Bio in --guild only ('' removes it)."""

    def run(self) -> int:
        return asyncio.run(_discord_profile(self))


@dataclasses.dataclass(frozen=True)
class DiscordMcp:
    """Discord read tools for a local MCP client (stdio, owner level)."""

    def run(self) -> int:
        import discord

        from discord_agent.daemon import GuildRegistry
        from discord_agent.discord_read import DiscordReader, build_stdio
        from discord_agent.policy import Policy
        from discord_agent.store import Store

        config, p = load()
        policy = Policy.load(p.policy_file)
        registry = GuildRegistry(Store(p.state_db), lambda: policy)
        state: dict = {}

        async def http():
            if "client" not in state:
                client = discord.Client(intents=discord.Intents.none(),
                                        proxy=os.environ.get("DAGENT_DISCORD_PROXY") or None)
                await client.login(discord_token())
                state["client"] = client
            return state["client"].http

        reader = DiscordReader(http, lambda: policy, registry.place)
        build_stdio(reader).run(transport="stdio")
        return 0


async def _discord_check(fix: bool = False) -> int:
    import discord

    from discord_agent.gateway.bot import invite_url
    from discord_agent.policy import Policy

    config, p = load()
    policy = Policy.load(p.policy_file)
    client = discord.Client(intents=discord.Intents.none(),
                            proxy=os.environ.get("DAGENT_DISCORD_PROXY") or None)
    ok = True
    try:
        await client.login(discord_token())
        app = await client.application_info()
        flags = app.flags
        content = flags.gateway_message_content or flags.gateway_message_content_limited
        if not content and fix:
            await app.edit(flags=discord.ApplicationFlags(
                gateway_message_content_limited=True,
                gateway_presence_limited=flags.gateway_presence_limited,
                gateway_guild_members_limited=flags.gateway_guild_members_limited))
            app = await client.application_info()
            flags = app.flags
            content = flags.gateway_message_content or flags.gateway_message_content_limited
        print(f"application: {app.name} ({app.id})")
        print(f"{'ok ' if content else 'ERR'} message content intent: {'on' if content else 'off'}"
              + ("" if content or fix else " (run with --fix to turn it on)"))
        print(f"{'WARN' if app.bot_public else 'ok '} public bot: {'on' if app.bot_public else 'off'}"
              + (" (anyone can invite it; unregistered servers stay silent)" if app.bot_public else ""))
        ok &= bool(content)
        owners = ([str(mbr.id) for mbr in app.team.members] if app.team
                  else [str(app.owner.id)] if app.owner else [])
        if not policy.data.owners:
            print(f"ok  owners: policy.yaml lists none, so the application owner(s) "
                  f"{', '.join(owners) or '(none)'} act as owners; add them to `owners` in "
                  f"{p.policy_file} to make it explicit")
        else:
            missing = [o for o in owners if o not in policy.owners]
            print(f"{'WARN' if missing else 'ok '} owners: " + (
                f"app owner id(s) {', '.join(missing)} not in policy owners" if missing
                else "app owners are policy owners"))
        print(f"invite: {invite_url(app.id)}")
        async for guild in client.fetch_guilds():
            print(f"guild {guild.id} {guild.name!r}")
            # This bot registers only global commands; server commands are left over from
            # another program that used the same application, and nothing answers them.
            stale = await client.http.get_guild_commands(app.id, guild.id)
            if stale and fix:
                await client.http.bulk_upsert_guild_commands(app.id, guild.id, [])
                print(f"ok  removed leftover server commands: "
                      f"{', '.join('/' + c['name'] for c in stale)}")
            elif stale:
                print(f"WARN leftover server commands nothing answers: "
                      f"{', '.join('/' + c['name'] for c in stale)} (run with --fix to remove)")
    except discord.LoginFailure:
        print(f"ERR {TOKEN_REJECTED}", file=sys.stderr)
        return 1
    finally:
        await client.close()
    return 0 if ok else 1


async def _discord_profile(args: DiscordProfile) -> int:
    import discord

    if not args.guild and any(v is not None for v in (args.nick, args.guild_avatar,
                                                      args.guild_banner, args.guild_bio)):
        raise SystemExit("--nick, --guild-avatar, --guild-banner and --guild-bio need --guild")
    for picture in (args.avatar, args.banner, args.app_icon, args.guild_avatar, args.guild_banner):
        image(picture)  # fail on a missing file before logging in
    client = discord.Client(intents=discord.Intents.none(),
                            proxy=os.environ.get("DAGENT_DISCORD_PROXY") or None)
    try:
        await client.login(discord_token())
        assert client.user is not None
        user: dict = {}
        if args.name:
            user["username"] = args.name
        if args.avatar is not None:
            user["avatar"] = image(args.avatar)
        if args.banner is not None:
            user["banner"] = image(args.banner)
        if user:
            await client.user.edit(**user)
            print(f"updated bot user: {', '.join(user)}")
        app_changes: dict = {}
        if args.description is not None:
            app_changes["description"] = args.description
        if args.app_icon is not None:
            app_changes["icon"] = image(args.app_icon)
        app = await client.application_info()
        if app_changes:
            app = await app.edit(**app_changes)
            print(f"updated application: {', '.join(app_changes)}")
        member = None
        if args.guild:
            guild = await client.fetch_guild(int(args.guild))
            member = await guild.fetch_member(client.user.id)
            local: dict = {}
            if args.nick is not None:
                local["nick"] = args.nick or None
            if args.guild_avatar is not None:
                local["avatar"] = image(args.guild_avatar)
            if args.guild_banner is not None:
                local["banner"] = image(args.guild_banner)
            if args.guild_bio is not None:
                local["bio"] = args.guild_bio or None
            if local:
                await member.edit(**local)
                member = await guild.fetch_member(client.user.id)
                print(f"updated profile in {guild.name}: {', '.join(local)}")
        me = await client.fetch_user(client.user.id)
        print(f"username:    {me.name}")
        print(f"avatar:      {me.avatar.url if me.avatar else '(default)'}")
        print(f"banner:      {me.banner.url if me.banner else '(none)'}")
        print(f"application: {app.name} ({app.id})")
        print(f"about me:    {app.description or '(empty)'}")
        print(f"app icon:    {app.icon.url if app.icon else '(none)'}")
        if member is not None:
            print(f"in {member.guild.name}: nick {member.nick or '(none)'}, "
                  f"avatar {member.guild_avatar.url if member.guild_avatar else '(global)'}")
        print(f"application name: edit it at https://discord.com/developers/applications/{app.id}"
              "/information")
    except discord.LoginFailure:
        print(f"ERR {TOKEN_REJECTED}", file=sys.stderr)
        return 1
    except discord.HTTPException as error:
        print(f"ERR Discord refused the change: {error.status} {error.text}", file=sys.stderr)
        if error.status == 429 or "rate" in (error.text or "").lower():
            print("Discord limits username and avatar changes to a few per hour; try later.",
                  file=sys.stderr)
        return 1
    finally:
        await client.close()
    return 0
