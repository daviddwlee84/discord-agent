# discord-agent

A customizable Discord agent shell. Each conversation is a [Pi](https://pi.dev) agent
session in its own Discord thread; tools come from an MCP tools service; servers,
conversations, schedules and costs are managed from a terminal dashboard.

```
Discord ─┐                       ┌ agent backend (Pi over RPC, one worker per conversation)
terminal ┼─> discord-agent ──────┤   ├ MCP: tools service (plugins: memory, clock, run_python, yours)
schedule ┘   daemon              │   ├ MCP: Discord read / draft / schedule (served by the daemon)
             ├ router, policy    │   └ MCP: servers from your config
             ├ scheduler         └ admin API (Unix socket) ─> lazydcagent (CLI + TUI)
             └ SQLite store
```

- **One thread, one session.** In a thread-mode channel any message opens a thread with
  its own agent session; everything said there continues it, no mention needed. A
  message sent while the agent works is queued, steers the run, or interrupts it.
  `/btw` and `/fork` branch a conversation into a new thread.
- **Audience tiers.** `public < team < private` by default, all configurable. A
  conversation's tier comes from the channel it starts in and decides its tools, its
  exec mode and where its answers may be posted. A signed token carries it to the tools,
  so the boundary does not depend on the model following instructions.
- **Many servers.** New servers stay silent until an owner registers them. Each server
  has its own settings, admins, quotas, memory and schedules, clamped by the owner's
  policy, and no server can read another's notes or messages.
- **Agent packs.** Prompts, skills, Pi extensions, MCP servers, tool plugins, knowledge
  and translations come from packs layered over a generic core, so a specialized agent
  is a pack, not a fork.
- **Schedules.** Cron, interval, one-off prompts, reminders and heartbeats, with
  idempotent runs and a re-check of permissions before every run.
- **`lazydcagent`.** A Go CLI with `--json` for scripts and a dashboard for people.

## Quick start

Requirements: Node ≥ 22.19, [uv](https://docs.astral.sh/uv/), Python ≥ 3.12, a Discord
application with the Message Content intent, and a model provider Pi supports.

```sh
git clone https://github.com/daviddwlee84/discord-agent && cd discord-agent
npm ci && uv sync                          # pinned Pi runtime + Python dependencies
uv run discord-agent setup                 # instance in ~/.local/state/discord-agent
$EDITOR ~/.local/state/discord-agent/policy.yaml   # owners: [your Discord user id]
uv run discord-agent set-secret discord_token
uv run discord-agent dev login public      # a provider login per tier (also team, private)
uv run discord-agent discord-check         # verifies the app, prints the invite link
uv run discord-agent run                   # tools service + Discord daemon
```

Invite the bot, then register the server from the terminal:

```sh
cd lazy && go install ./cmd/lazydcagent
lazydcagent guilds list
lazydcagent guilds register <server id> --max-tier team
lazydcagent                                # the dashboard
```

Write in a channel: the bot opens a thread and answers there.

## Documentation

See the [documentation site](https://daviddwlee84.github.io/discord-agent/) (sources in
[docs/](docs/index.md)):
[conversations](docs/conversations.md), [packs](docs/packs.md),
[multiple servers](docs/multi-server.md), [schedules](docs/scheduler.md),
[admin API](docs/admin-api.md), [lazydcagent](docs/lazydcagent.md),
[security](docs/security.md), [operations](docs/operations.md),
[architecture](docs/architecture.md).

## Development

```sh
just test        # pytest, including real Pi workers driven by a scripted model
just lint
just lazy-test   # go vet + go test for lazydcagent
just openapi     # regenerate api/openapi.v1.json after changing admin routes
```

Pi is pinned exactly in `package.json`, and Python dependencies are capped in
`pyproject.toml`; upgrades go in only after a release is at least 14 days old.

## License

[MIT](LICENSE)
