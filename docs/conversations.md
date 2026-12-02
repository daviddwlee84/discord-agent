# Conversations

## One thread, one session

Each channel has a mode (per server, overridable per channel):

| Mode | A message in the channel | Inside a bot thread |
|---|---|---|
| `thread` (default) | opens a thread named after it, with a new session | every message continues the session |
| `mention` | answers in place when the bot is mentioned; a button moves it into a thread | same |
| `off` | ignored; only slash commands work | same |

To get one-off answers in place (no thread), switch the channel or the whole server
to `mention`:

```text
/agent channel set mode:mention                  # this channel
/agent guild set key:mode value:"mention"        # every channel of this server
```

`guild_defaults: {mode: mention}` in `policy.yaml` does the same for every server.
In a `thread` channel, `/ask` (or the **Ask the agent about this** message menu)
still answers in place.

A reply to one of the bot's answers continues that answer's session anywhere. In a DM,
the bot continues your last DM conversation for two hours.

When Discord archives a thread, its worker is released; the session's history is kept,
and writing in the thread again continues it.

## While the agent is working

A message sent during a run is handled by the channel's `when_busy` setting:

- `follow_up` (default): queued, answered when the current run ends;
- `steer`: delivered to the running agent before its next model call;
- `interrupt`: stops the run and starts on the new message.

End a message with `. queue`, `. steer` or `. interrupt` to choose for that message.

## Commands

| Command | Does |
|---|---|
| `/new prompt [profile] [file]` | start a conversation in a new thread |
| `/ask prompt` | answer in place (inside a thread: continue it) |
| `/stop` | stop the current run and drop queued messages |
| `/queue message`, `/clear-queue` | queue explicitly; drop the queue |
| `/btw prompt` | ask a side question in a new thread, copied from this one; the run continues |
| `/fork` | copy this conversation into a new thread |
| `/compact` | summarize older context to free the context window |
| `/profile name` | switch profile (for example `quick` to `research`) from the next message |
| `/context` | token use, cost and context window of this conversation |
| `/session` | the session id and settings |
| `/resume session_id` | reopen an earlier session in a new thread |
| `/archive` | end the conversation and archive the thread |
| `/memory add/list/search/remove` | notes the bot keeps for this channel or server |
| `/remind when text` | a reminder (no model involved) |
| `/status` | bot status and today's usage here |

Admins also have `/agent`, `/model` and `/schedule` ([multiple servers](multi-server.md),
[schedules](scheduler.md)).

## Context the agent sees

Messages arrive as `[name]: text`. Attachments (images up to 5 MB, text files up to
256 KB) are passed to the model. A conversation started in place also gets recent
channel messages as quoted context; start a message with `[l50]` to include the last 50.
