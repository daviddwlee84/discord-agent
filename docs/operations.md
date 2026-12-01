# Operations

## Instance directory

```
$DAGENT_HOME/                     default ~/.local/state/discord-agent
  env, agent.yaml, policy.yaml, profiles.yaml
  secrets/                        tool_hmac_key, admin_token, discord_token (0600)
  state.db                        sessions, servers, schedules, usage, audit, events
  memory/                         notes (tools service)
  agents/<tier>/                  Pi provider login per tier
  workspaces/<tier>/              rendered Pi working directory
  sessions/<tier>/<server>/       Pi session files
  scratch/<tier>/<server>/<id>/   bash working directories
  audit/                          chat-*.jsonl, tools-*.jsonl
  run/                            admin.sock, discord.heartbeat, worker pid files
```

Back up `state.db`, `memory/`, `sessions/` and `secrets/`.

## Services

- `deploy/install.sh` installs the checkout under `~/.local/share/discord-agent` with
  systemd user units for the tools service and the daemon (hardened: read-only system,
  credential directories hidden).
- `deploy/docker/compose.yaml` runs both from one image with the instance in a volume.

`policy.yaml` reloads on change. Configuration changes to `agent.yaml` or packs need a
restart. `discord-agent doctor` checks the instance, Pi, logins, the tools service and
the admin socket.

## Upgrades

Pi is pinned exactly in `package.json`; Python dependencies are capped in
`pyproject.toml`. Upgrade only to releases at least 14 days old, then run the tests
(they drive real Pi workers with a scripted model) and the evals of your packs
(`discord-agent dev eval`).

## Logs

- `audit/chat-YYYYMMDD.jsonl`: sessions, prompts, tool calls, answers, refusals.
- `audit/tools-YYYYMMDD.jsonl`: every tools-service call with its tier and outcome.
- The admin audit (`lazydcagent audit`): every administrative change, with its actor.
