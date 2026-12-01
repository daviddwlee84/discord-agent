# Security model

The bot answers people who did not write its prompts, so its boundaries are enforced
outside the model.

## Tiers

A conversation's tier is fixed by the place it starts in and never lowered; its answers
may only be posted where the audience tier is at least as high. The tier decides the
worker's tools (file tools only where the tier allows them), its exec mode ceiling and
which tools-service tools it may call. Places at a tier marked `require_hidden` must be
hidden from @everyone, or the bot refuses there.

## Signed tokens

The daemon mints an HMAC-signed token per worker: tier, session, exec mode, server and
channel. The tools service and the daemon's Discord tools trust only the token, never
tool arguments. Workers never receive the signing key, the Discord token or the admin
token, and secrets of MCP servers reach only the tiers that use them.

## Code execution

| Mode | What runs | Ceiling |
|---|---|---|
| `none` | no code | everywhere |
| `run_python` | one sandboxed `systemd-run` unit per call: no network, read-only files | chat and schedules |
| `bash-sandbox` | bash in an OS sandbox (Seatbelt or bubblewrap): credential paths unreadable, writes only to scratch, network allowlist | chat |
| `bash` | bash without an OS sandbox | terminal only |

Ceilings are in code; configuration can only lower them. A worker whose mode is above
its ceiling refuses to start. Inside every worker the gate extension also refuses tools
outside the allow list, file access outside the read roots or under credential paths,
and commands that reach other machines, control services or read stored credentials.

## Leaks to lower tiers

Answers, thread titles and drafts bound for places below the top tier are checked against
a denylist (from packs, or `$DAGENT_HOME/denylist.txt`); a hit withholds the message and
alerts the owners. Tool results below the top tier have long numeric ids masked.

## Actions

The model cannot post, schedule or delete on its own. `discord_draft` and
`schedule_propose` only create proposals that a person confirms by DM. The bot never
mentions anyone.
