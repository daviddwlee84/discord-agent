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

## Bot profile

`discord-agent discord-profile` shows the bot's username, avatar, banner, About Me and
application icon; flags change them:

```sh
uv run discord-agent discord-profile --name Helper --avatar ~/art/avatar.png \
  --banner ~/art/banner.png --description "Ask me in #help."
uv run discord-agent discord-profile --guild 123456789012345678 --nick "Ops Helper" \
  --guild-avatar ~/art/ops.png --guild-bio "On call for this server."
```

- Images are PNG, JPEG, GIF or WebP files; `none` removes one.
- `--description` is the application description, shown as the bot's About Me.
- Discord limits username and avatar changes to a few per hour.
- The application's own name is edited in the Developer Portal (General Information).

## Command line

`discord-agent --help` lists the commands; every command has `--help`. Exit codes: 0 ok,
1 a check or action failed, 2 usage error. The CLI is built with
[Tyro](https://brentyi.github.io/tyro/): each command is a frozen dataclass in
`src/discord_agent/cli/` whose fields are its options.

Shell completion (zsh; bash takes `bash` and a file named `discord-agent`):

```sh
mkdir -p ~/.zfunc
uv run discord-agent --tyro-write-completion zsh ~/.zfunc/_discord-agent
# ~/.zshrc: fpath+=~/.zfunc; autoload -Uz compinit && compinit
```

## Upgrades

Pi is pinned exactly in `package.json`; Python dependencies are capped in
`pyproject.toml`. Upgrade only to releases at least 14 days old, then run the tests
(they drive real Pi workers with a scripted model) and the evals of your packs
(`discord-agent dev eval`).

## Logs

- `audit/chat-YYYYMMDD.jsonl`: sessions, prompts, tool calls, answers, refusals.
- `audit/tools-YYYYMMDD.jsonl`: every tools-service call with its tier and outcome.
- The admin audit (`lazydcagent audit`): every administrative change, with its actor.
