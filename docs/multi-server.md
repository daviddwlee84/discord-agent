# Multiple servers

## Onboarding

When the bot joins a server it records it as `pending` and stays silent there (commands
answer "not enabled yet"); owners get a DM. An owner activates it:

```sh
lazydcagent guilds register <id> --max-tier team
```

or with `/agent guild register` in the server. `policy.yaml` `onboarding` can instead
activate listed servers on join (`mode: allowlist`), leave denied ones at once, and leave
servers still pending after `auto_leave_after_h`.

## Settings and ceilings

A server's effective settings come from three layers: `guild_defaults` in
`policy.yaml`, the server's entry under `guilds:` there (file-managed), and its runtime
overlay edited with `lazydcagent guilds set`, the admin API or `/agent guild set`. The
result is clamped to the owner's ceilings:

- no channel or default tier above the server's `max_tier`;
- only models listed in `allowed_models`;
- limits no looser than `guild_defaults`, schedule intervals no shorter.

Clamps are reported as warnings (`lazydcagent guilds show`). Runtime edits take an
optional `If-Match: <config_version>` so concurrent edits do not overwrite each other;
every change lands in the audit log.

## Who administers what

- **Owners** (`policy.yaml`): everything, in every server.
- **Server admins**: users or roles listed in the server's `admins`, and members with
  Discord's Manage Server permission (unless `trust_manage_guild: false`). They change
  their own server's settings within the clamps, and manage its schedules and notes.
- A role named in `blocked_roles` (for example `no-agent`) cannot use the bot there.

## Isolation

- Session files and scratch directories are separated per server and are never readable
  by agent tools.
- Worker tokens carry their server; memory reads and searches never cross servers.
  Global notes are written only by owners and read only where `memory.read_global` is on.
- Discord read tools read only the conversation's own server (owners may allow specific
  cross-server reads with `cross_guild_read`), and only when the server enabled them.
- Drafts and schedules target only the conversation's own server.
- `max_concurrent_workers`, `daily_prompts` and `daily_cost_usd` apply per server;
  usage is recorded per model call with its server, user and cost.
