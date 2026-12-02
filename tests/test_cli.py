"""The Tyro command line keeps the argparse-era surface: same subcommands, positionals
and flags, so docs, the justfile, systemd units and the Docker image still work."""

import pytest
import tyro

from discord_agent import cli
from discord_agent.cli import dev, discord_app, instance

SUBCOMMANDS = [["setup"], ["run"], ["doctor"], ["set-secret"], ["discord-check"],
               ["discord-profile"], ["discord-mcp"], ["openapi"], ["dev"], ["dev", "pi"],
               ["dev", "attach"], ["dev", "ask"], ["dev", "tools-check"], ["dev", "login"],
               ["dev", "eval"]]


def parse(*argv: str):
    return tyro.cli(cli.Command, args=list(argv), prog="discord-agent",
                    config=(tyro.conf.OmitSubcommandPrefixes, tyro.conf.FlagCreatePairsOff))


@pytest.mark.parametrize("argv", SUBCOMMANDS, ids=" ".join)
def test_every_command_has_help(argv, capsys):
    with pytest.raises(SystemExit) as exit_:
        cli.main([*argv, "--help"])
    assert exit_.value.code == 0
    assert "usage: discord-agent" in capsys.readouterr().out


@pytest.mark.parametrize(("argv", "expected"), [
    (["run"], instance.Run("all")),
    (["run", "discord"], instance.Run("discord")),
    (["setup", "--no-npm"], instance.Setup(no_npm=True)),
    (["set-secret", "discord_token", "-q", "--force"],
     instance.SetSecret("discord_token", force=True, quiet=True)),
    (["discord-check", "--fix"], discord_app.DiscordCheck(fix=True)),
    (["discord-profile", "--guild", "1", "--nick", ""],
     discord_app.DiscordProfile(guild="1", nick="")),
    (["dev", "pi", "private", "--profile", "quick", "--exec", "bash"],
     dev.Dev(dev.Pi("private", profile="quick", exec="bash"))),
    (["dev", "ask", "public", "what is up"], dev.Dev(dev.Ask("public", "what is up"))),
    (["dev", "login", "team"], dev.Dev(dev.Login("team"))),
    (["dev", "login"], dev.Dev(dev.Login())),
    (["dev", "login", "team", "openai-codex", "--api-key"],
     dev.Dev(dev.Login("team", "openai-codex", api_key=True))),
    (["dev", "eval", "a", "b", "--tier", "team"], dev.Dev(dev.Eval(("a", "b"), tier="team"))),
])
def test_argv_maps_to_commands(argv, expected):
    assert parse(*argv) == expected


@pytest.mark.parametrize("argv", [["run", "everything"], ["set-secret", "nope"],
                                  ["dev", "pi", "private", "--exec", "root"], ["frobnicate"]])
def test_bad_input_is_a_usage_error(argv):
    with pytest.raises(SystemExit) as exit_:
        cli.main(argv)
    assert exit_.value.code == 2
