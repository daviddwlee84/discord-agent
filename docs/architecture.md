# Architecture

## Processes

- **The daemon** (`discord-agent run discord`): the Discord gateway, the router and
  policy, the server registry, the scheduler, the admin API, the Discord tools for
  workers, and the agent backend that runs one worker per active conversation.
- **The tools service** (`discord-agent-tools`): an MCP server with the tool plugins.
  It can run on another machine (next to data it serves); it trusts only signed tokens.
- **Workers**: `pi --mode rpc` processes, started with a fixed set of tools, extensions,
  skills and prompts for their tier, and stopped when idle.

## The backend seam

The daemon talks to agents through two small interfaces (`discord_agent.agent`):
`AgentBackend` (acquire, release, abort, reap) and `AgentSession` (submit with a
when-busy policy, abort, compact, stats). Progress arrives as `TurnEvent`s on a `Sink`,
each prompt ending with exactly one `done` event. The Pi RPC backend is the only
implementation; the interface is kept small so a durable runtime (for example
Pi Durable) can be added without touching the surfaces, and the scheduler's job and run
model maps onto durable tasks with idempotent request ids.

## Why Pi over RPC

| Option | Trade-off |
|---|---|
| Pi over RPC (chosen) | one process per conversation: crash isolation, per-tier environment and sandbox, real Pi behavior in tests |
| Pi SDK in a Node daemon | in-process and recommended for Node hosts, but SDK APIs change between minor releases |
| Pi Durable | durable conversations, queues and tasks built in; experimental API, so it is a future backend, not the base |

## Modules

| Module | Role |
|---|---|
| `settings`, `workspace` | agent config, packs, prompts, skills, MCP servers per tier |
| `execmode`, `policy`, `guilds`, `router` | ceilings, tiers, server config and clamps, routing |
| `daemon` | sessions, quotas, usage, worker launch |
| `backends/pi_rpc` | Pi RPC client, session worker, pool, command line |
| `gateway` | Discord events, commands, the answer sink, post-tool hooks |
| `scheduler` | jobs and runs |
| `admin` | service layer, HTTP API, event hub |
| `discord_agent_tools` | tools service, plugin registry, tokens, memory, run_python |
