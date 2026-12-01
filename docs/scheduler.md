# Schedules

| Kind | Spec | Posts |
|---|---|---|
| `cron` | `0 9 * * 1-5` in a time zone | the agent's answer |
| `interval` | `30m`, `2h`, `1d` | the agent's answer |
| `once` | `2026-12-03 09:00` or `in 2h` | the agent's answer |
| `remind` | like `once` or `cron` | the text itself (no model) |
| `heartbeat` | an interval | the answer, unless it is `NOTHING_TO_REPORT` |

Create them with `/schedule add` (admins), `/remind` (anyone, reminders only),
`lazydcagent jobs add`, or let the agent propose one with `schedule_propose`: the person
who asked confirms it by DM before anything is scheduled.

Who may schedule model runs: owners; server admins only where the server sets
`scheduler.admins_may_schedule_llm`. Runs are at least `min_interval_s` apart (default
15 minutes), and a server has at most `max_jobs`.

## Every run checks again

A job's tier is fixed when it is created (the target channel's tier). Before each run
the scheduler checks that the server is active, that the creator is still an owner or
admin, and that the channel's tier is not below the job's; otherwise the job pauses and
its creator is told. Scheduled runs use the `schedule` surface, whose exec ceiling is
`run_python`: nobody is watching a scheduled run.

## Reliability

- A run's id is `<job>:<scheduled time>`, stored before it starts: a restart never posts
  the same slot twice.
- Missed slots follow the job's `misfire` policy: `run_once` (default) or `skip`.
- Overlapping runs are skipped; three failures in a row pause the job.
- `lazydcagent jobs runs <id>` shows outcomes (`posted`, `quiet`, `missed`, `paused`, …).
