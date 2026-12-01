# lazydcagent

A Go client for the [admin API](admin-api.md): scriptable subcommands, and a dashboard
when run bare in a terminal.

```sh
cd lazy && go install ./cmd/lazydcagent
lazydcagent              # dashboard
lazydcagent --help
```

It finds the daemon through `$DAGENT_HOME` (socket and token); override with
`--socket`, `--addr host:port` and `--token-file`, or `LAZYDCAGENT_SOCKET`,
`LAZYDCAGENT_ADDR`, `LAZYDCAGENT_TOKEN_FILE`.

## Dashboard

```
╭─● 1 Servers (3)────────────╮╭─  Details──────────────────────────────────╮
│  active   Book Club        ││b block   l leave                           │
│  active   Game Night       ││                                            │
│▶ pending  Spam Farm        ││id            303                           │
╰────────────────────────────╯│status        pending                       │
╭─  2 Conversations (1)──────╮│max tier      team                          │
│▶ -        What should we r…││                                            │
╰────────────────────────────╯╰────────────────────────────────────────────╯
╭─  Events (live)────────────────────────────────────────────────────────────╮
│03:43:45 audit    guild.register 202 actor=local detail=max_tier=public     │
╰────────────────────────────────────────────────────────────────────────────╯
```

| Keys | |
|---|---|
| `↑/↓`, `j/k`, `g/G` | move |
| `Tab`, `Shift+Tab`, `1`–`3` | switch panes |
| `/` | filter (typing owns every key; `Esc` clears) |
| `R`, `Ctrl+R` | refresh (also every 5 s and on events) |
| Servers | `r` register, `b` block, `u` unblock, `l` leave |
| Conversations | `x` stop the run, `c` close the idle worker |
| Schedules | `p` pause/resume, `n` run now, `d` delete |
| `m` | toggle mouse capture (to select text) |
| `?`, `q` | help, quit |

Actions that change something name their target and ask for `y`. The selection follows
the same server, conversation or schedule across refreshes. `NO_COLOR` keeps every
marker (`▶`, `●`) without colors.

## Scripting

Every subcommand prints a table, or JSON with `--json`, and exits 0 on success, 1 when
the daemon refused or failed, 2 on usage errors.

```sh
lazydcagent guilds list --status pending --json
lazydcagent guilds set 123 limits.daily_prompts 200
lazydcagent jobs add --guild 123 --channel 456 --kind cron --spec '0 9 * * 1-5' \
  --tz Asia/Taipei --prompt 'Summarize yesterday in this channel'
lazydcagent usage --by model --days 30
lazydcagent events --topics jobs,audit
```
