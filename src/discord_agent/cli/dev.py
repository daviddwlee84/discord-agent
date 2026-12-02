"""Developer tools: the agent in Pi's terminal UI, one-off questions, logins, evals."""

from __future__ import annotations

import asyncio
import dataclasses
import os
import subprocess
import sys
import uuid
from typing import Annotated, Literal

import tyro

from discord_agent import settings
from discord_agent.cli._common import load, provider_gaps, provider_hint
from discord_agent.config import Paths
from discord_agent_tools import auth

Tier = Annotated[str, tyro.conf.arg(metavar="TIER", help="tier (see agent.yaml)")]
ExecMode = Annotated[Literal[settings.EXEC_MODES] | None,  # type: ignore[valid-type]
                     tyro.conf.arg(metavar="MODE", help="exec mode override, within the tier's "
                                   f"ceiling: {', '.join(settings.EXEC_MODES)}")]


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


@dataclasses.dataclass(frozen=True)
class Pi:
    """The agent in Pi's terminal UI."""

    tier: tyro.conf.Positional[Tier]
    profile: str = "research"
    """Profile (see agent.yaml)."""
    session: Annotated[str | None, tyro.conf.arg(metavar="ID")] = None
    """Resume this session id."""
    exec: ExecMode = None

    def run(self) -> int:
        config, p = load()
        _, argv, env, sid = _worker(config, p, self.tier, self.profile, self.session, rpc=False,
                                    exec_override=self.exec)
        print(f"session {sid}", file=sys.stderr)
        os.chdir(p.workspace(self.tier))
        os.execvpe(argv[0], argv, env)
        return 0


@dataclasses.dataclass(frozen=True)
class Attach:
    """Open a chat session in the terminal UI."""

    session: tyro.conf.Positional[str]
    """Session id."""

    def run(self) -> int:
        from discord_agent.backends.pi_rpc.pool import session_active_elsewhere
        from discord_agent.store import Store

        config, p = load()
        row = Store(p.state_db).session(self.session)
        if row is None:
            raise SystemExit(f"no session {self.session}")
        pid = session_active_elsewhere(p.run / "sessions", self.session)
        if pid:
            raise SystemExit(f"the daemon holds this session (pid {pid}); release it first "
                             f"(`lazydcagent sessions release {self.session}`)")
        return Pi(tier=row.tier, profile=row.profile, session=self.session).run()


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


@dataclasses.dataclass(frozen=True)
class Ask:
    """One question over RPC; prints the answer."""

    tier: tyro.conf.Positional[Tier]
    question: tyro.conf.Positional[str]
    """The question."""
    profile: str = "quick"
    """Profile (see agent.yaml)."""

    def run(self) -> int:
        config, p = load()
        return asyncio.run(_ask(config, p, self.tier, self.profile, self.question))


@dataclasses.dataclass(frozen=True)
class ToolsCheck:
    """Report a worker's active tools (no model call)."""

    tier: tyro.conf.Positional[Tier]
    profile: str = "quick"
    """Profile (see agent.yaml)."""

    def run(self) -> int:
        config, p = load()

        async def run() -> int:
            from discord_agent.backends.pi_rpc.worker import PiWorker

            _, argv, env, _ = _worker(config, p, self.tier, self.profile, None, rpc=True)
            worker = PiWorker(argv, p.workspace(self.tier), env)
            await worker.start()
            try:
                result = await worker.prompt_and_wait("/agent-tools")
            finally:
                await worker.close()
            for notice in result.notices:
                print(notice.get("message"))
            return 0

        return asyncio.run(run())


@dataclasses.dataclass(frozen=True)
class Login:
    """Log a model provider in for one tier (stored in $DAGENT_HOME/agents/<tier>)."""

    tier: tyro.conf.Positional[Tier]
    provider: tyro.conf.Positional[tuple[str, ...]] = ()
    """Provider ids for Pi's login (default: Pi asks)."""

    def run(self) -> int:
        config, p = load()
        from discord_agent.backends.pi_rpc.launch import pi_binary
        from discord_agent.workspace import Runtime

        runtime = Runtime.load(config, p, load_tools=False)
        env = {**os.environ, "PI_CODING_AGENT_DIR": str(p.agent_dir(self.tier))}
        p.agent_dir(self.tier).mkdir(parents=True, exist_ok=True)
        print(f"Logging in for tier {self.tier} only (stored in {p.agent_dir(self.tier)}); "
              "logins in ~/.pi/agent are not shared with the bot.", file=sys.stderr)
        code = subprocess.call([pi_binary(runtime), "auth", "login", *self.provider], env=env)
        need = provider_gaps(config, p).get(self.tier, {})
        for provider, uses in need.items():
            print(f"note: {provider_hint(self.tier, provider, uses)}", file=sys.stderr)
        return code


@dataclasses.dataclass(frozen=True)
class Eval:
    """Golden-question evals from the agent's packs."""

    cases: tyro.conf.Positional[tuple[str, ...]] = ()
    """Case ids (default: all)."""
    tier: Annotated[str | None, tyro.conf.arg(metavar="TIER")] = None
    """Only this tier."""

    def run(self) -> int:
        from discord_agent import evals

        config, p = load()
        return evals.main(config, p, self)


DevCommand = Pi | Attach | Ask | ToolsCheck | Login | Eval


@dataclasses.dataclass(frozen=True)
class Dev:
    """Developer tools: pi, attach, ask, tools-check, login, eval."""

    command: Annotated[DevCommand, tyro.conf.arg(name="")]

    def run(self) -> int:
        return self.command.run()
