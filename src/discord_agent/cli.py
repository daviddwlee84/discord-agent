"""discord-agent: set up and run the agent. Day-to-day administration is `lazydcagent`.

  setup          create the instance (keys, admin token, sample configs) and check Pi
  run            run the Discord daemon, the tools service, or both
  doctor         check the instance, Pi, configs and the running services
  set-secret     store a secret (discord_token: the bot token from the Developer Portal)
  discord-check  verify the bot token and app settings; print the invite link
  discord-profile show or change the bot's name, avatar, banner and about me
  discord-mcp    Discord read tools for a local MCP client (stdio, owner level)
  openapi        write the admin API's OpenAPI document
  dev ...        developer tools: pi (terminal UI), ask, attach, tools-check, eval
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

from discord_agent import settings
from discord_agent.config import REPO, Paths, checkout_sha, paths, tools_url
from discord_agent_tools import auth, instance

SECRETS = ("discord_token", "tool_hmac_key", "admin_token")
TOKEN_REJECTED = ("the Discord token was rejected. Reset it on the Bot page of "
                  "https://discord.com/developers/applications and store the new one with "
                  "`discord-agent set-secret discord_token`")


def _load(home: Path | None = None) -> tuple[settings.AgentConfig, Paths]:
    instance.load_env()
    p = paths()
    try:
        config = settings.load(home=p.home)
    except settings.ConfigError as error:
        raise SystemExit(f"agent config: {error}") from error
    return config, p


def _write_secret(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(value.strip() + "\n")


def cmd_setup(args: argparse.Namespace) -> int:
    p = paths()
    p.home.mkdir(parents=True, exist_ok=True)
    print(f"instance: {p.home}")
    for name, generated in (("tool_hmac_key", secrets.token_urlsafe(48)),
                            ("admin_token", secrets.token_urlsafe(32))):
        path = p.secret(name)
        if path.is_file():
            print(f"  ok   secrets/{name}")
        else:
            _write_secret(path, generated)
            print(f"  new  secrets/{name}")
    for name in ("env", "agent.yaml", "policy.yaml", "profiles.yaml"):
        target = p.home / name
        source = REPO / "config" / (name.replace(".yaml", ".example.yaml") if name != "env"
                                    else "env.example")
        if target.exists():
            print(f"  ok   {name}")
        elif source.is_file():
            shutil.copyfile(source, target)
            print(f"  new  {name} (from {source.name}; edit it)")
    if not (REPO / "node_modules" / ".bin" / "pi").exists() and not args.no_npm:
        print("installing the pinned Pi runtime (npm ci)…")
        subprocess.run(["npm", "ci"], cwd=REPO, check=False)
    config, p = _load()
    from discord_agent.workspace import Runtime

    Runtime.load(config, p, load_tools=False)
    for tier in config.tier_names:
        p.agent_dir(tier).mkdir(parents=True, exist_ok=True)
    from discord_agent import onboarding

    print(onboarding.setup_next_steps(str(p.home)))
    return 0


def _confirm(question: str) -> bool:
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def cmd_set_secret(args: argparse.Namespace) -> int:
    from discord_agent import onboarding

    p = paths()
    target = p.secret(args.name)
    interactive = sys.stdin.isatty()
    if args.generate:
        value = secrets.token_urlsafe(48 if args.name == "tool_hmac_key" else 32)
    else:
        if interactive:
            import getpass

            if not args.quiet:
                print(onboarding.SECRET_HELP[args.name], file=sys.stderr)
            if target.is_file():
                print(f"(this replaces the existing secrets/{args.name})", file=sys.stderr)
            value = getpass.getpass(f"{args.name}: ")
        else:
            value = sys.stdin.read()
        result = onboarding.check(args.name, value)
        if result.problem and not args.force:
            print(f"warning: {result.problem}", file=sys.stderr)
            if not (interactive and _confirm("store it anyway?")):
                print("nothing stored" + ("" if interactive else " (use --force to store it anyway)"),
                      file=sys.stderr)
                return 1
        value = result.value
        if result.application_id:
            print(f"bot id in token: {result.application_id} "
                  f"({onboarding.PORTAL}/{result.application_id}/bot)")
    if not value.strip():
        print("empty value; nothing stored", file=sys.stderr)
        return 1
    _write_secret(target, value)
    print(f"stored secrets/{args.name}")
    if not args.quiet:
        print(onboarding.NEXT_STEPS[args.name])
    return 0


def discord_token() -> str:
    explicit = os.environ.get("DISCORD_TOKEN")
    if explicit:
        return explicit
    path = paths().secret("discord_token")
    if not path.is_file():
        raise SystemExit("no Discord token: run `discord-agent set-secret discord_token` "
                         "(it explains where to find the token)")
    return path.read_text().strip()


def cmd_run(args: argparse.Namespace) -> int:
    config, p = _load()
    import logging

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    procs = []
    if args.what in ("tools", "all"):
        procs.append(subprocess.Popen([sys.executable, "-m", "discord_agent_tools.server"]))
        if args.what == "tools":
            return procs[0].wait()
    try:
        import discord

        from discord_agent import i18n
        from discord_agent.daemon import Daemon
        from discord_agent.gateway.bot import AgentBot

        i18n.install(i18n.Catalog(config.layers, config.locale))
        for tier, need in provider_gaps(config, p).items():
            for provider, uses in need.items():
                logging.getLogger("discord_agent").warning(
                    "%s", provider_hint(tier, provider, uses))
        daemon = Daemon.open(config, p, surface="discord")
        bot = AgentBot(daemon, proxy=os.environ.get("DAGENT_DISCORD_PROXY") or None)
        try:
            bot.run(discord_token(), log_handler=None)
        except discord.LoginFailure:
            print(TOKEN_REJECTED, file=sys.stderr)
            return 1
    finally:
        for proc in procs:
            proc.terminate()
    return 0


def provider_gaps(config: settings.AgentConfig, p: Paths) -> dict[str, dict[str, list[str]]]:
    """{tier: {provider: [profiles using it]}} for models a tier has no login for."""
    from discord_agent import providers
    from discord_agent.profiles import Profiles

    profiles = Profiles.load(p.profiles_file, list(config.profiles))
    gaps = {}
    for tier in config.tier_names:
        models = {profile: profiles.resolve(tier, profile).model for profile in config.profiles}
        need = providers.missing(models, p.agent_dir(tier))
        if need:
            gaps[tier] = need
    return gaps


def provider_hint(tier: str, provider: str, uses: list[str]) -> str:
    return (f"tier {tier} uses {provider} ({', '.join(uses)}) but has no login for it: run "
            f"`discord-agent dev login {tier}`, or change the models in profiles.yaml")


def _check(ok: bool, label: str, detail: str = "") -> bool:
    print(f"{'ok ' if ok else 'ERR'} {label}{': ' + detail if detail else ''}")
    return ok


def cmd_doctor(args: argparse.Namespace) -> int:
    config, p = _load()
    good = True
    good &= _check(p.home.is_dir(), "instance", str(p.home))
    for name in ("tool_hmac_key", "admin_token", "discord_token"):
        good &= _check(p.secret(name).is_file(), f"secrets/{name}")
    good &= _check(p.policy_file != p.example_policy, "policy", str(p.policy_file))
    print(f"    tiers {', '.join(config.tier_names)} · profiles {', '.join(config.profiles)}")
    print(f"    layers {', '.join(Path(x).name for x in config.layers)}")
    from discord_agent.policy import Policy, PolicyError
    from discord_agent.profiles import Profiles

    try:
        Policy.load(p.policy_file)
        good &= _check(True, "policy parses")
    except PolicyError as error:
        good &= _check(False, "policy parses", str(error))
    try:
        profiles = Profiles.load(p.profiles_file, list(config.profiles))
        for tier in config.tier_names:
            for profile in config.profiles:
                profiles.resolve(tier, profile)
        good &= _check(True, "profiles resolve", str(p.profiles_file))
    except (ValueError, OSError) as error:
        good &= _check(False, "profiles resolve", str(error))
    from discord_agent.backends.pi_rpc.launch import pi_binary
    from discord_agent.workspace import Runtime

    runtime = Runtime.load(config, p)
    pi = pi_binary(runtime)
    try:
        version = subprocess.run([pi, "--version"], capture_output=True, text=True, timeout=30)
        good &= _check(version.returncode == 0, "pi", f"{pi} {version.stdout.strip()}")
    except OSError as error:
        good &= _check(False, "pi", str(error))
    try:
        gaps = provider_gaps(config, p)
    except (ValueError, OSError):
        gaps = {}
    for tier in config.tier_names:
        need = gaps.get(tier, {})
        good &= _check(not need, f"provider login for {tier}", "; ".join(
            provider_hint(tier, provider, uses) for provider, uses in need.items()))
    _check(bool(runtime.tools), "tool plugins", ", ".join(t.name for t in runtime.tools))
    import urllib.error
    import urllib.request

    health = tools_url().rsplit("/mcp", 1)[0] + "/healthz"
    try:
        with urllib.request.urlopen(health, timeout=3) as response:
            good &= _check(True, "tools service", json.loads(response.read()).get("version", ""))
    except (urllib.error.URLError, OSError) as error:
        good &= _check(False, "tools service", f"{health}: {error}")
    socket = p.admin_socket
    _check(socket.exists(), "admin API socket", str(socket) if socket.exists() else
           "not running (it starts with the daemon)")
    print(f"build {checkout_sha()}")
    return 0 if good else 1


async def _discord_check(fix: bool = False) -> int:
    import discord

    from discord_agent.gateway.bot import invite_url
    from discord_agent.policy import Policy

    config, p = _load()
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


def cmd_discord_check(args: argparse.Namespace) -> int:
    return asyncio.run(_discord_check(fix=args.fix))


def _image(value: str | None) -> bytes | None:
    """An image flag: a file path, or `none` to remove the image."""
    if value is None or value.lower() == "none":
        return None
    path = Path(value).expanduser()
    if not path.is_file():
        raise SystemExit(f"no such image: {path}")
    return path.read_bytes()


async def _discord_profile(args: argparse.Namespace) -> int:
    import discord

    if not args.guild and any(v is not None for v in (args.nick, args.guild_avatar,
                                                      args.guild_banner, args.guild_bio)):
        raise SystemExit("--nick, --guild-avatar, --guild-banner and --guild-bio need --guild")
    for image in (args.avatar, args.banner, args.app_icon, args.guild_avatar, args.guild_banner):
        _image(image)  # fail on a missing file before logging in
    client = discord.Client(intents=discord.Intents.none(),
                            proxy=os.environ.get("DAGENT_DISCORD_PROXY") or None)
    try:
        await client.login(discord_token())
        assert client.user is not None
        user: dict = {}
        if args.name:
            user["username"] = args.name
        if args.avatar is not None:
            user["avatar"] = _image(args.avatar)
        if args.banner is not None:
            user["banner"] = _image(args.banner)
        if user:
            await client.user.edit(**user)
            print(f"updated bot user: {', '.join(user)}")
        app_changes: dict = {}
        if args.description is not None:
            app_changes["description"] = args.description
        if args.app_icon is not None:
            app_changes["icon"] = _image(args.app_icon)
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
                local["avatar"] = _image(args.guild_avatar)
            if args.guild_banner is not None:
                local["banner"] = _image(args.guild_banner)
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


def cmd_discord_profile(args: argparse.Namespace) -> int:
    return asyncio.run(_discord_profile(args))


def cmd_discord_mcp(args: argparse.Namespace) -> int:
    """Discord read tools over stdio for an MCP client on the owner's machine."""
    import discord

    from discord_agent.daemon import GuildRegistry
    from discord_agent.discord_read import DiscordReader, build_stdio
    from discord_agent.policy import Policy
    from discord_agent.store import Store

    config, p = _load()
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


def cmd_openapi(args: argparse.Namespace) -> int:
    from discord_agent.admin.http import write_openapi

    target = Path(args.output)
    write_openapi(target)
    print(f"wrote {target}")
    return 0


# -- developer tools ------------------------------------------------------------------


def _worker(config: settings.AgentConfig, p: Paths, tier: str, profile: str,
            session_id: str | None, rpc: bool, exec_override: str | None = None):
    from discord_agent import execmode
    from discord_agent.agent.backend import SessionSpec
    from discord_agent.backends.pi_rpc import launch
    from discord_agent.profiles import Profiles
    from discord_agent.workspace import Runtime

    runtime = Runtime.load(config, p)
    runtime.render(tier)
    profiles = Profiles.load(p.profiles_file, list(config.profiles))
    choice = profiles.resolve(tier, profile)
    mode = exec_override or profiles.resolve_exec(tier, profile, "terminal")
    execmode.check_ceiling(config, tier, "terminal", mode)
    sid = session_id or f"terminal-{uuid.uuid4().hex[:12]}"
    spec = SessionSpec(tier, profile, mode, choice.model, choice.thinking)
    placement = launch.Placement(surface="terminal", session_id=sid)
    token = auth.mint(auth.load_key(), tier, sid, exec_mode=mode, scope={"surface": "terminal"})
    argv = launch.pi_argv(runtime, spec, rpc=rpc, placement=placement)
    env = launch.pi_env(runtime, spec, token, placement=placement)
    return runtime, argv, env, sid


def cmd_dev_pi(args: argparse.Namespace) -> int:
    config, p = _load()
    _, argv, env, sid = _worker(config, p, args.tier, args.profile, args.session, rpc=False,
                                exec_override=args.exec)
    print(f"session {sid}", file=sys.stderr)
    os.chdir(p.workspace(args.tier))
    os.execvpe(argv[0], argv, env)
    return 0


def cmd_dev_attach(args: argparse.Namespace) -> int:
    from discord_agent.backends.pi_rpc.pool import session_active_elsewhere
    from discord_agent.store import Store

    config, p = _load()
    row = Store(p.state_db).session(args.session)
    if row is None:
        raise SystemExit(f"no session {args.session}")
    pid = session_active_elsewhere(p.run / "sessions", args.session)
    if pid:
        raise SystemExit(f"the daemon holds this session (pid {pid}); release it first "
                         f"(`lazydcagent sessions release {args.session}`)")
    args.tier, args.profile, args.exec = row.tier, row.profile, None
    return cmd_dev_pi(args)


async def _ask(config, p, tier: str, profile: str, question: str) -> int:
    from discord_agent.backends.pi_rpc.worker import PiWorker

    _, argv, env, sid = _worker(config, p, tier, profile, None, rpc=True)
    worker = PiWorker(argv, p.workspace(tier), env)
    await worker.start()
    try:
        result = await worker.prompt_and_wait(question)
    finally:
        await worker.close()
    for call in result.tool_calls:
        print(f"· {call.name} {'ERR' if call.is_error else 'ok'}", file=sys.stderr)
    if result.error:
        print(f"error: {result.error}", file=sys.stderr)
        return 1
    print(result.text or "")
    return 0


def cmd_dev_ask(args: argparse.Namespace) -> int:
    config, p = _load()
    return asyncio.run(_ask(config, p, args.tier, args.profile, args.question))


def cmd_dev_tools_check(args: argparse.Namespace) -> int:
    config, p = _load()

    async def run() -> int:
        from discord_agent.backends.pi_rpc.worker import PiWorker

        _, argv, env, _ = _worker(config, p, args.tier, args.profile, None, rpc=True)
        worker = PiWorker(argv, p.workspace(args.tier), env)
        await worker.start()
        try:
            result = await worker.prompt_and_wait("/agent-tools")
        finally:
            await worker.close()
        for notice in result.notices:
            print(notice.get("message"))
        return 0

    return asyncio.run(run())


def cmd_dev_login(args: argparse.Namespace) -> int:
    config, p = _load()
    from discord_agent.backends.pi_rpc.launch import pi_binary
    from discord_agent.workspace import Runtime

    runtime = Runtime.load(config, p, load_tools=False)
    env = {**os.environ, "PI_CODING_AGENT_DIR": str(p.agent_dir(args.tier))}
    p.agent_dir(args.tier).mkdir(parents=True, exist_ok=True)
    print(f"Logging in for tier {args.tier} only (stored in {p.agent_dir(args.tier)}); "
          "logins in ~/.pi/agent are not shared with the bot.", file=sys.stderr)
    code = subprocess.call([pi_binary(runtime), "auth", "login", *args.provider], env=env)
    need = provider_gaps(config, p).get(args.tier, {})
    for provider, uses in need.items():
        print(f"note: {provider_hint(args.tier, provider, uses)}", file=sys.stderr)
    return code


def cmd_dev_eval(args: argparse.Namespace) -> int:
    from discord_agent import evals

    config, p = _load()
    return evals.main(config, p, args)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="discord-agent", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("setup", help="create or check the instance directory")
    s.add_argument("--no-npm", action="store_true", help="do not install Pi with npm")
    s.set_defaults(func=cmd_setup)
    r = sub.add_parser("run", help="run the daemon and/or the tools service")
    r.add_argument("what", nargs="?", choices=("all", "discord", "tools"), default="all")
    r.set_defaults(func=cmd_run)
    sub.add_parser("doctor", help="check the instance and services").set_defaults(func=cmd_doctor)
    ss = sub.add_parser(
        "set-secret", help="store a secret in the instance",
        description="Store a secret in $DAGENT_HOME/secrets. Reads a hidden prompt on a "
                    "terminal, stdin otherwise. discord_token: the bot token from the Discord "
                    "Developer Portal (Applications > your app > Bot > Reset Token). "
                    "tool_hmac_key and admin_token are generated by `setup`; pass --generate "
                    "to rotate them.")
    ss.add_argument("name", choices=SECRETS)
    ss.add_argument("--generate", action="store_true", help="generate a random value")
    ss.add_argument("--force", action="store_true",
                    help="store the value even if it does not look like this secret")
    ss.add_argument("--quiet", "-q", action="store_true", help="no guidance or next steps")
    ss.set_defaults(func=cmd_set_secret)
    dc = sub.add_parser("discord-check", help="verify the Discord application")
    dc.add_argument("--fix", action="store_true",
                    help="turn the message content intent on and remove leftover server commands")
    dc.set_defaults(func=cmd_discord_check)
    pr = sub.add_parser(
        "discord-profile", help="show or change the bot's name, avatar, banner and about me",
        description="Show the bot's Discord profile, or change it. Images are file paths "
                    "(PNG, JPEG, GIF, WebP); pass `none` to remove one. Discord rate-limits "
                    "username and avatar changes (a few per hour). Per-server flags need --guild.")
    pr.add_argument("--name", help="bot username (global)")
    pr.add_argument("--avatar", metavar="IMAGE", help="bot avatar (global)")
    pr.add_argument("--banner", metavar="IMAGE", help="profile banner (global)")
    pr.add_argument("--description", metavar="TEXT",
                    help="the application description, shown as the bot's About Me")
    pr.add_argument("--app-icon", metavar="IMAGE", help="the application icon")
    pr.add_argument("--guild", metavar="ID", help="server for the per-server flags below")
    pr.add_argument("--nick", help="nickname in --guild ('' removes it)")
    pr.add_argument("--guild-avatar", metavar="IMAGE", help="avatar in --guild only")
    pr.add_argument("--guild-banner", metavar="IMAGE", help="banner in --guild only")
    pr.add_argument("--guild-bio", metavar="TEXT", help="bio in --guild only ('' removes it)")
    pr.set_defaults(func=cmd_discord_profile)
    sub.add_parser("discord-mcp", help="Discord read tools over stdio").set_defaults(
        func=cmd_discord_mcp)
    oa = sub.add_parser("openapi", help="write the admin API OpenAPI document")
    oa.add_argument("--output", default=str(REPO / "api" / "openapi.v1.json"))
    oa.set_defaults(func=cmd_openapi)

    dev = sub.add_parser("dev", help="developer tools").add_subparsers(dest="dev", required=True)
    tiers_help = "tier (see agent.yaml)"
    pi = dev.add_parser("pi", help="the agent in Pi's terminal UI")
    pi.add_argument("tier", help=tiers_help)
    pi.add_argument("--profile", default="research")
    pi.add_argument("--session")
    pi.add_argument("--exec", choices=settings.EXEC_MODES)
    pi.set_defaults(func=cmd_dev_pi)
    at = dev.add_parser("attach", help="open a chat session in the terminal UI")
    at.add_argument("session")
    at.set_defaults(func=cmd_dev_attach)
    ask = dev.add_parser("ask", help="one question over RPC")
    ask.add_argument("tier", help=tiers_help)
    ask.add_argument("question")
    ask.add_argument("--profile", default="quick")
    ask.set_defaults(func=cmd_dev_ask)
    tc = dev.add_parser("tools-check", help="report a worker's active tools (no model call)")
    tc.add_argument("tier", help=tiers_help)
    tc.add_argument("--profile", default="quick")
    tc.set_defaults(func=cmd_dev_tools_check)
    lg = dev.add_parser("login", help="log a model provider in for a tier")
    lg.add_argument("tier", help=tiers_help)
    lg.add_argument("provider", nargs="*")
    lg.set_defaults(func=cmd_dev_login)
    ev = dev.add_parser("eval", help="golden-question evals from the agent's packs")
    ev.add_argument("cases", nargs="*")
    ev.add_argument("--tier")
    ev.set_defaults(func=cmd_dev_eval)
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
