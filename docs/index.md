# discord-agent

A customizable Discord agent shell: each conversation is a [Pi](https://pi.dev) agent
session in its own Discord thread, tools come from an MCP tools service, and servers,
conversations, schedules and costs are managed with `lazydcagent`.

- [Getting started](getting-started.md): install, configure, invite, register.
- [Conversations](conversations.md): threads, queueing and steering, commands.
- [Agent packs](packs.md): turn the generic shell into a specialized agent.
- [Multiple servers](multi-server.md): onboarding, per-server settings, isolation.
- [Schedules](scheduler.md): cron, reminders, heartbeats.
- [Admin API](admin-api.md) and [lazydcagent](lazydcagent.md).
- [Security model](security.md), [operations](operations.md),
  [architecture](architecture.md).

```mermaid
flowchart LR
  D[Discord] --> G[gateway]
  G --> R[router and policy]
  R --> B[agent backend: one Pi worker per conversation]
  B --> T[tools service]
  B --> DT[Discord tools in the daemon]
  S[scheduler] --> B
  A[admin API] --> L[lazydcagent]
```

The diagram: Discord messages pass through the gateway and the router, which picks or
creates a conversation; a Pi worker answers it with tools from the tools service and the
daemon's Discord tools. The scheduler starts conversations on its own; the admin API
serves `lazydcagent`.
