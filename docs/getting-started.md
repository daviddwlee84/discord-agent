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

## Create the Discord application

1. Open the [Discord Developer Portal](https://discord.com/developers/applications) and
   click **New Application** (or pick an existing one).
2. On the **Bot** page, click **Reset Token** and copy the token. Discord shows it only
   once. A bot token has three dot-separated parts; the **Client Secret** (OAuth2 page)
   and the **Public Key** (General Information page) are different values.
3. On the same page, under **Privileged Gateway Intents**, turn on **Message Content
   Intent** (`discord-check --fix` below can also do it). Turn **Public Bot** off if only
   you should be able to invite the bot.
4. Find your own user id: in Discord, **User Settings > Advanced > Developer Mode**, then
   right-click your name and choose **Copy User ID**.

## Configure

1. `policy.yaml`: put your Discord user id in `owners`. While the list is empty, the
   Discord application's owner (or its team members) act as owners, and the daemon logs
   a warning; listing ids explicitly turns that fallback off.
2. `profiles.yaml`: the default models per tier and profile (the example uses
   `anthropic/...`). Step 3 can switch a tier to the provider you sign in.
3. Sign a model provider in for each tier. Each tier has its own Pi directory
   (`$DAGENT_HOME/agents/<tier>`), so the public tier never spends a private login; a
   login made with Pi itself (`~/.pi/agent`) is not used. Subscriptions sign in with an
   account (`anthropic` for Claude Pro/Max, `openai-codex` for ChatGPT Plus/Pro); other
   providers take an API key. An API key in the instance `env` file (e.g.
   `ANTHROPIC_API_KEY`) also works, for every tier.

   ```sh
   uv run discord-agent dev login          # every tier: logins, models, what is missing
   uv run discord-agent dev login private  # pick a provider, sign in, pick its models
   ```

   After signing in, `dev login` offers to point the tier's profiles that cannot run at
   the new provider; it stores the choice as a runtime override (the same as
   `/model set`), so `profiles.yaml` is left as written. For a tier anyone can use,
   prefer an API key with a spending limit over your personal subscription.

4. Store the bot token and check the application:

   ```sh
   uv run discord-agent set-secret discord_token
   uv run discord-agent discord-check --fix
   ```

   With `--fix`, `discord-check` also removes server-scoped slash commands left by
   another program that used the same application (this bot registers only global
   commands, so nothing would answer them: Discord shows "The application did not
   respond").

   On a terminal, `set-secret` repeats the portal steps above and reads the token from
   a hidden prompt; otherwise it reads stdin. It refuses values that look like a
   Client Secret, a Public Key or an id (`--force` overrides) and prints the bot id
   found in the token. `discord-check` logs in, reports the intents and owners, and
   prints the invite link.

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
