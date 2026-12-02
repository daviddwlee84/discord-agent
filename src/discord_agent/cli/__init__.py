"""discord-agent: set up and run the agent. Day-to-day administration is `lazydcagent`.

Every command is a frozen dataclass whose fields are its options (field docstrings are
the help text) and whose ``run()`` returns the exit code: 0 ok, 1 a check or action
failed, 2 usage error (from Tyro). Shell completion:
``discord-agent --tyro-write-completion zsh ~/.zfunc/_discord-agent``.
"""

from __future__ import annotations

import tyro

from discord_agent.cli._common import (  # noqa: F401 - re-exported for callers and tests
    SECRETS,
    TOKEN_REJECTED,
    discord_token,
    provider_gaps,
    provider_hint,
)
from discord_agent.cli.dev import Dev, _worker  # noqa: F401
from discord_agent.cli.discord_app import DiscordCheck, DiscordMcp, DiscordProfile
from discord_agent.cli.instance import Doctor, Openapi, Run, SetSecret, Setup

Command = (Setup | Run | Doctor | SetSecret | DiscordCheck | DiscordProfile | DiscordMcp
           | Openapi | Dev)


DESCRIPTION = """Set up and run the Discord agent. Day-to-day administration is `lazydcagent`.

Exit codes: 0 ok, 1 a check or action failed, 2 usage error.
Completion: discord-agent --tyro-write-completion zsh ~/.zfunc/_discord-agent"""


def main(argv: list[str] | None = None) -> int:
    command = tyro.cli(Command, args=argv, prog="discord-agent", description=DESCRIPTION,
                       config=(tyro.conf.OmitSubcommandPrefixes, tyro.conf.FlagCreatePairsOff))
    return int(command.run() or 0)
