"""AgentBot must not shadow discord.Client's API by accident.

`discord-agent run` calls `bot.run(token, log_handler=None)`; a turn method once named
`run` replaced Client.run and the daemon crashed at start.
"""

import inspect

import discord

from discord_agent.gateway.bot import AgentBot

DELIBERATE_OVERRIDES = {"setup_hook", "close"}


def test_no_accidental_client_overrides():
    own = {name for name in vars(AgentBot) if not name.startswith("__")}
    inherited = {name for name in own if any(hasattr(base, name) for base in AgentBot.__mro__[1:])}
    assert inherited <= DELIBERATE_OVERRIDES, sorted(inherited - DELIBERATE_OVERRIDES)


def test_run_is_the_client_entry_point():
    assert AgentBot.run is discord.Client.run
    assert "log_handler" in inspect.signature(AgentBot.run).parameters
