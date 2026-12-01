# Getting started

## Requirements

- Node 22.19 or newer (for the pinned Pi runtime), Python 3.12+, [uv](https://docs.astral.sh/uv/).
- A Discord application with a bot user and the **Message Content** intent.
- An account with a model provider Pi supports (API key or subscription).
- Optional: Go 1.25+ for `lazydcagent`; Linux with a systemd user manager for `run_python`.

## Install

```sh
git clone https://github.com/daviddwlee84/discord-agent && cd discord-agent
npm ci && uv sync
uv run discord-agent setup
```

`setup` creates the instance directory (`$DAGENT_HOME`, default
`~/.local/state/discord-agent`) with a tool-signing key, an admin token and sample
`env`, `agent.yaml`, `policy.yaml` and `profiles.yaml`. Everything the bot learns or
stores lives there, never in the checkout.

## Configure

1. `policy.yaml`: put your Discord user id in `owners`.
2. `profiles.yaml`: pick models per tier and profile.
3. Log a provider in for each tier (each tier has its own login, so a public tier can use
   a separate, budgeted key):

   ```sh
   uv run discord-agent dev login public
   uv run discord-agent dev login team
   uv run discord-agent dev login private
   ```

4. Store the bot token and check the application:

   ```sh
   uv run discord-agent set-secret discord_token
   uv run discord-agent discord-check --fix
   ```

   `discord-check` prints the invite link.

## Run

```sh
uv run discord-agent run          # tools service and Discord daemon
uv run discord-agent doctor       # in another terminal
```

Invite the bot to a server. It stays silent there until you register the server:

```sh
lazydcagent guilds register <server id> --max-tier team
```

or use `/agent guild register` inside the server. Then write in a channel: the bot
opens a thread and answers in it.

## Try it without Discord

```sh
uv run discord-agent dev ask public "What time is it in Taipei?"
uv run discord-agent dev pi private     # the agent in Pi's terminal UI
```
