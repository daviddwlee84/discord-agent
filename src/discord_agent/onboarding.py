"""Guidance printed by `setup` and `set-secret`, and a shape check for pasted secrets.

Nothing here talks to Discord; `discord-agent discord-check` does the live checks.
"""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass

PORTAL = "https://discord.com/developers/applications"

SECRET_HELP = {
    "discord_token": f"""\
Where to get the bot token (Discord Developer Portal):
  1. Open {PORTAL} and pick your application,
     or click "New Application" to create one.
  2. Open the "Bot" page in the left sidebar.
  3. Click "Reset Token" and copy the token. Discord shows it only once.
     It looks like three dot-separated parts: MTIz....GAbCdE.xyz...
     The "Client Secret" (OAuth2 page) and the "Public Key" (General Information
     page) are different values and will not work here.
  4. On the same "Bot" page, under "Privileged Gateway Intents", turn on
     "Message Content Intent" (or run `discord-agent discord-check --fix` later).
  Optional: turn "Public Bot" off so only you can invite it.
Paste the token below (input is hidden).""",
    "tool_hmac_key": """\
tool_hmac_key signs the tokens the agent uses to call the tools service.
`discord-agent setup` already generated one; replace it only to rotate it, preferably
with `--generate`. Restart both services afterwards (`discord-agent run`): sessions
started with the old key lose access to their tools.""",
    "admin_token": """\
admin_token authorises `lazydcagent` and other admin API clients.
`discord-agent setup` already generated one; replace it only to rotate it, preferably
with `--generate`. Restart the daemon afterwards; `lazydcagent` reads the new file on
its next start.""",
}

NEXT_STEPS = {
    "discord_token": """\
next:
  discord-agent discord-check --fix   verify the token, turn the Message Content intent
                                      on, and print the invite link
  Then put your Discord user id in policy.yaml `owners` if you have not yet
  (Discord: User Settings > Advanced > Developer Mode, then right-click your name >
  Copy User ID).""",
    "tool_hmac_key": "next: restart `discord-agent run` so both services use the new key",
    "admin_token": "next: restart the daemon; reconnect `lazydcagent`",
}


def setup_next_steps(home: str) -> str:
    return f"""\
next steps:
  1. Bot token:     discord-agent set-secret discord_token
                    (the prompt explains where to find it in the Developer Portal)
  2. Check the app: discord-agent discord-check --fix   (prints the invite link)
  3. Owners:        put your Discord user id in {home}/policy.yaml `owners`
                    (User Settings > Advanced > Developer Mode, right-click yourself >
                    Copy User ID)
  4. Models:        log a provider in for each tier: discord-agent dev login <tier>
  5. Run:           discord-agent run, invite the bot, then register the server with
                    `lazydcagent guilds register <guild id>`
Full guide: https://daviddwlee84.github.io/discord-agent/getting-started/"""


@dataclass(frozen=True)
class Check:
    value: str
    """The value to store (whitespace, quotes and a `Bot ` prefix removed)."""
    problem: str | None = None
    """Why the value does not look like this secret; None when it looks right."""
    application_id: str | None = None
    """The bot's user id encoded in a Discord token (usually the application id)."""


_TOKEN = re.compile(r"^([A-Za-z0-9_-]{17,40})\.([A-Za-z0-9_-]{5,10})\.([A-Za-z0-9_-]{20,})$")


def _decode_id(segment: str) -> str | None:
    try:
        raw = base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
    except (binascii.Error, ValueError):
        return None
    text = raw.decode("ascii", errors="replace")
    return text if text.isdigit() and 17 <= len(text) <= 20 else None


def check_discord_token(raw: str) -> Check:
    value = raw.strip().strip("\"'").strip()
    if value.lower().startswith("bot "):
        value = value[4:].strip()
    if not value:
        return Check(value, "empty value")
    if value.isdigit():
        return Check(value, "this is a numeric id (application or user id), not the bot token")
    if re.fullmatch(r"[0-9a-f]{64}", value):
        return Check(value, "this looks like the Public Key from General Information, "
                            "not the bot token")
    match = _TOKEN.match(value)
    if not match:
        if "." not in value and re.fullmatch(r"[A-Za-z0-9_-]{20,40}", value):
            return Check(value, "this looks like the OAuth2 Client Secret, not the bot token")
        return Check(value, "this does not look like a Discord bot token "
                            "(expected three dot-separated parts)")
    app_id = _decode_id(match.group(1))
    if app_id is None:
        return Check(value, "the first part of the token does not encode a Discord id")
    return Check(value, None, app_id)


def check(name: str, raw: str) -> Check:
    if name == "discord_token":
        return check_discord_token(raw)
    value = raw.strip()
    if len(value) < 24:
        return Check(value, f"{name} is short ({len(value)} characters); use --generate")
    return Check(value)
