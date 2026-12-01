"""Daemon state in SQLite (``<home>/state.db``).

- ``sessions``: one row per agent session, with the tier fixed at creation, the
  profile, where it lives (server, channel, thread) and its status.
- ``links``: chat messages (the bot's answers and the prompts they answer) that
  continue a session when someone replies to them.
- ``drafts``: posts waiting for a person's confirmation.
- ``model_overrides``: model changes made with ``/model``, layered over profiles.yaml.
- ``guilds`` / ``admin_audit``: the server registry and every administrative change.
- ``jobs`` / ``job_runs``: scheduled prompts and reminders, and each time they ran.
- ``usage``: token and cost figures per model call, for quotas and reports.
- ``events``: a sequence of notable events, read by the admin API's event stream.

Conversation text is not stored here; it lives in the agent's session files.
Schema changes are numbered migrations (``PRAGMA user_version``).
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

MIGRATIONS: list[str] = [
    # 1: sessions, links, drafts, model overrides
    """
    CREATE TABLE IF NOT EXISTS sessions (
        id TEXT PRIMARY KEY,
        tier TEXT NOT NULL,
        profile TEXT NOT NULL,
        surface TEXT NOT NULL,
        guild_id TEXT,
        channel_id TEXT,
        thread_id TEXT UNIQUE,
        created_by TEXT,
        knowledge_sha TEXT,
        title TEXT,
        created_at REAL NOT NULL,
        last_active REAL NOT NULL,
        label TEXT,
        seed TEXT
    );
    CREATE TABLE IF NOT EXISTS links (
        message_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(id),
        created_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS drafts (
        id TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        tier TEXT NOT NULL,
        requester TEXT NOT NULL,
        origin TEXT NOT NULL,
        target_channel TEXT NOT NULL,
        target_guild TEXT,
        reply_to TEXT,
        mode TEXT NOT NULL,
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        sources TEXT NOT NULL,
        files TEXT NOT NULL,
        confirm_message TEXT,
        posted_message TEXT,
        posted_thread TEXT,
        error TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS model_overrides (
        tier TEXT NOT NULL,
        profile TEXT NOT NULL,
        model TEXT NOT NULL,
        thinking TEXT NOT NULL,
        set_by TEXT,
        set_at REAL NOT NULL,
        PRIMARY KEY (tier, profile)
    );
    """,
    # 2: thread-first sessions, server registry, audit, jobs, usage, events
    """
    ALTER TABLE sessions ADD COLUMN status TEXT NOT NULL DEFAULT 'active';
    ALTER TABLE sessions ADD COLUMN workspace TEXT;
    ALTER TABLE sessions ADD COLUMN forked_from TEXT;
    ALTER TABLE sessions ADD COLUMN moved_to TEXT;
    CREATE INDEX IF NOT EXISTS sessions_guild ON sessions (guild_id, last_active);
    CREATE TABLE IF NOT EXISTS guilds (
        guild_id TEXT PRIMARY KEY,
        name TEXT,
        status TEXT NOT NULL,
        max_tier TEXT,
        config TEXT NOT NULL DEFAULT '{}',
        config_version INTEGER NOT NULL DEFAULT 1,
        joined_at REAL,
        registered_by TEXT,
        registered_at REAL,
        updated_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS admin_audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        actor TEXT NOT NULL,
        action TEXT NOT NULL,
        guild_id TEXT,
        target TEXT,
        detail TEXT
    );
    CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        guild_id TEXT,
        channel_id TEXT NOT NULL,
        delivery TEXT NOT NULL DEFAULT 'channel',
        kind TEXT NOT NULL,
        spec TEXT NOT NULL,
        tz TEXT NOT NULL DEFAULT 'UTC',
        prompt TEXT NOT NULL,
        profile TEXT,
        tier TEXT NOT NULL,
        session_mode TEXT NOT NULL DEFAULT 'fresh',
        session_id TEXT,
        created_by TEXT NOT NULL,
        created_via TEXT NOT NULL,
        status TEXT NOT NULL,
        next_run_at REAL,
        last_run_at REAL,
        misfire TEXT NOT NULL DEFAULT 'run_once',
        grace_s INTEGER NOT NULL DEFAULT 3600,
        overlap TEXT NOT NULL DEFAULT 'skip',
        notify TEXT NOT NULL DEFAULT 'always',
        failures INTEGER NOT NULL DEFAULT 0,
        max_failures INTEGER NOT NULL DEFAULT 3,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS jobs_due ON jobs (status, next_run_at);
    CREATE TABLE IF NOT EXISTS job_runs (
        id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL REFERENCES jobs(id),
        scheduled_for REAL NOT NULL,
        started_at REAL,
        finished_at REAL,
        outcome TEXT,
        session_id TEXT,
        message_id TEXT,
        error TEXT
    );
    CREATE INDEX IF NOT EXISTS job_runs_job ON job_runs (job_id, scheduled_for);
    CREATE TABLE IF NOT EXISTS usage (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        guild_id TEXT,
        channel_id TEXT,
        user_id TEXT,
        session_id TEXT,
        tier TEXT,
        profile TEXT,
        model TEXT,
        input INTEGER NOT NULL DEFAULT 0,
        output INTEGER NOT NULL DEFAULT 0,
        cache_read INTEGER NOT NULL DEFAULT 0,
        cache_write INTEGER NOT NULL DEFAULT 0,
        cost REAL NOT NULL DEFAULT 0,
        surface TEXT
    );
    CREATE INDEX IF NOT EXISTS usage_guild ON usage (guild_id, ts);
    CREATE TABLE IF NOT EXISTS events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        topic TEXT NOT NULL,
        type TEXT NOT NULL,
        guild_id TEXT,
        data TEXT NOT NULL
    );
    """,
]


@dataclass(frozen=True)
class SessionRow:
    id: str
    tier: str
    profile: str
    surface: str
    guild_id: str | None
    channel_id: str | None
    thread_id: str | None
    created_by: str | None
    knowledge_sha: str | None
    title: str | None
    created_at: float
    last_active: float
    label: str | None = None   # readable place, e.g. "My Server #general"
    seed: str | None = None    # context for the first prompt of a thread started from a card
    status: str = "active"     # active | archived | moved
    workspace: str | None = None
    forked_from: str | None = None
    moved_to: str | None = None


_SESSION_FIELDS = {f.name for f in fields(SessionRow)}


def _session(row: sqlite3.Row | None) -> SessionRow | None:
    if row is None:
        return None
    return SessionRow(**{k: v for k, v in dict(row).items() if k in _SESSION_FIELDS})


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA busy_timeout=5000")
            self._migrate()

    def _migrate(self) -> None:
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        for number, script in enumerate(MIGRATIONS, start=1):
            if number <= version:
                continue
            self._db.execute("BEGIN")
            try:
                for statement in (s.strip() for s in script.split(";")):
                    if statement:
                        self._db.execute(statement)
                self._db.execute(f"PRAGMA user_version = {number}")
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    @property
    def schema_version(self) -> int:
        return self._db.execute("PRAGMA user_version").fetchone()[0]

    def _one(self, sql: str, *args: object) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    def _all(self, sql: str, *args: object) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _run(self, sql: str, *args: object) -> int:
        with self._lock:
            return self._db.execute(sql, args).rowcount

    # -- sessions ---------------------------------------------------------------

    def create_session(self, session_id: str, *, tier: str, profile: str, surface: str,
                       guild_id: str | None = None, channel_id: str | None = None,
                       thread_id: str | None = None, created_by: str | None = None,
                       knowledge_sha: str | None = None, title: str | None = None,
                       label: str | None = None, workspace: str | None = None,
                       forked_from: str | None = None) -> SessionRow:
        now = time.time()
        self._run("INSERT INTO sessions (id, tier, profile, surface, guild_id, channel_id, "
                  "thread_id, created_by, knowledge_sha, title, created_at, last_active, label, "
                  "workspace, forked_from) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  session_id, tier, profile, surface, guild_id, channel_id, thread_id,
                  created_by, knowledge_sha, (title or "")[:200] or None, now, now,
                  (label or "")[:120] or None, workspace, forked_from)
        row = self.session(session_id)
        assert row is not None
        return row

    def session(self, session_id: str) -> SessionRow | None:
        return _session(self._one("SELECT * FROM sessions WHERE id = ?", session_id))

    def session_for_thread(self, thread_id: str) -> SessionRow | None:
        return _session(self._one("SELECT * FROM sessions WHERE thread_id = ?", str(thread_id)))

    def session_for_message(self, message_id: str) -> SessionRow | None:
        return _session(self._one("SELECT s.* FROM links l JOIN sessions s ON s.id = l.session_id "
                                  "WHERE l.message_id = ?", str(message_id)))

    def latest_session(self, *, surface: str, created_by: str, guild_id: str | None,
                       newer_than: float) -> SessionRow | None:
        return _session(self._one(
            "SELECT * FROM sessions WHERE surface = ? AND created_by = ? AND guild_id IS ? AND "
            "thread_id IS NULL AND status = 'active' AND last_active > ? "
            "ORDER BY last_active DESC LIMIT 1", surface, created_by, guild_id, newer_than))

    def sessions(self, *, guild_id: str | None = None, status: str | None = None,
                 limit: int = 100, before: float | None = None) -> list[SessionRow]:
        clauses, args = ["1 = 1"], []
        if guild_id is not None:
            clauses.append("guild_id = ?")
            args.append(guild_id)
        if status is not None:
            clauses.append("status = ?")
            args.append(status)
        if before is not None:
            clauses.append("last_active < ?")
            args.append(before)
        rows = self._all(f"SELECT * FROM sessions WHERE {' AND '.join(clauses)} "
                         f"ORDER BY last_active DESC LIMIT ?", *args, limit)
        return [s for s in (_session(r) for r in rows) if s is not None]

    def bind_thread(self, session_id: str, thread_id: str, profile: str | None = None) -> None:
        if profile is None:
            self._run("UPDATE sessions SET thread_id = ? WHERE id = ?", str(thread_id), session_id)
        else:
            self._run("UPDATE sessions SET thread_id = ?, profile = ? WHERE id = ?",
                      str(thread_id), profile, session_id)

    def set_profile(self, session_id: str, profile: str) -> None:
        self._run("UPDATE sessions SET profile = ? WHERE id = ?", profile, session_id)

    def set_status(self, session_id: str, status: str, moved_to: str | None = None) -> None:
        self._run("UPDATE sessions SET status = ?, moved_to = COALESCE(?, moved_to) WHERE id = ?",
                  status, moved_to, session_id)

    def move_thread(self, session_id: str, thread_id: str) -> None:
        """Rebind a session to a new thread (``/resume``); the old thread is released."""
        with self._lock:
            self._db.execute("UPDATE sessions SET thread_id = NULL WHERE thread_id = ?",
                             (str(thread_id),))
            self._db.execute("UPDATE sessions SET thread_id = ?, status = 'active' WHERE id = ?",
                             (str(thread_id), session_id))

    def set_title(self, session_id: str, title: str) -> None:
        self._run("UPDATE sessions SET title = ? WHERE id = ?", title[:200], session_id)

    def link(self, message_id: str, session_id: str) -> None:
        self._run("INSERT OR REPLACE INTO links VALUES (?,?,?)", str(message_id), session_id,
                  time.time())

    def set_seed(self, session_id: str, seed: str | None) -> None:
        self._run("UPDATE sessions SET seed = ? WHERE id = ?", seed, session_id)

    def touch(self, session_id: str) -> None:
        self._run("UPDATE sessions SET last_active = ? WHERE id = ?", time.time(), session_id)

    # -- drafts -----------------------------------------------------------------

    def create_draft(self, draft: dict) -> dict:
        now = time.time()
        row = {**draft, "status": draft.get("status", "pending"), "created_at": now,
               "updated_at": now}
        row["sources"] = json.dumps(row.get("sources") or [], ensure_ascii=False)
        row["files"] = json.dumps(row.get("files") or [], ensure_ascii=False)
        columns = ", ".join(row)
        self._run(f"INSERT INTO drafts ({columns}) VALUES ({', '.join('?' for _ in row)})",
                  *row.values())
        created = self.draft(row["id"])
        assert created is not None
        return created

    @staticmethod
    def _draft(row: sqlite3.Row) -> dict:
        out = dict(row)
        out["sources"] = json.loads(out["sources"])
        out["files"] = json.loads(out["files"])
        return out

    def draft(self, draft_id: str) -> dict | None:
        row = self._one("SELECT * FROM drafts WHERE id = ?", draft_id)
        return self._draft(row) if row else None

    def drafts(self, *, status: str | None = None, guild_id: str | None = None,
               limit: int = 100) -> list[dict]:
        clauses, args = ["1 = 1"], []
        if status:
            clauses.append("status = ?")
            args.append(status)
        if guild_id:
            clauses.append("target_guild = ?")
            args.append(guild_id)
        rows = self._all(f"SELECT * FROM drafts WHERE {' AND '.join(clauses)} "
                         f"ORDER BY created_at DESC LIMIT ?", *args, limit)
        return [self._draft(r) for r in rows]

    def update_draft(self, draft_id: str, **values: object) -> None:
        values["updated_at"] = time.time()
        assignments = ", ".join(f"{k} = ?" for k in values)
        self._run(f"UPDATE drafts SET {assignments} WHERE id = ?", *values.values(), draft_id)

    def drafts_since(self, requester: str, since: float) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM drafts WHERE requester = ? AND created_at > ?",
                        requester, since)
        return int(row["n"]) if row else 0

    # -- model overrides ------------------------------------------------------------

    def set_model_override(self, tier: str, profile: str, model: str, thinking: str,
                           set_by: str) -> None:
        self._run("INSERT OR REPLACE INTO model_overrides VALUES (?,?,?,?,?,?)", tier, profile,
                  model, thinking, set_by, time.time())

    def clear_model_override(self, tier: str, profile: str) -> bool:
        return self._run("DELETE FROM model_overrides WHERE tier = ? AND profile = ?",
                         tier, profile) > 0

    def model_override(self, tier: str, profile: str) -> tuple[str, str] | None:
        row = self._one("SELECT model, thinking FROM model_overrides WHERE tier = ? AND profile = ?",
                        tier, profile)
        return (row["model"], row["thinking"]) if row else None

    def model_overrides(self) -> list[dict]:
        return [dict(r) for r in self._all("SELECT * FROM model_overrides ORDER BY tier, profile")]

    # -- guilds -------------------------------------------------------------------

    def guild(self, guild_id: str) -> dict | None:
        row = self._one("SELECT * FROM guilds WHERE guild_id = ?", str(guild_id))
        if row is None:
            return None
        out = dict(row)
        out["config"] = json.loads(out["config"] or "{}")
        return out

    def guilds(self, status: str | None = None) -> list[dict]:
        rows = (self._all("SELECT * FROM guilds WHERE status = ? ORDER BY name", status)
                if status else self._all("SELECT * FROM guilds ORDER BY status, name"))
        out = []
        for row in rows:
            item = dict(row)
            item["config"] = json.loads(item["config"] or "{}")
            out.append(item)
        return out

    def upsert_guild(self, guild_id: str, *, name: str | None = None, status: str | None = None,
                     max_tier: str | None = None, registered_by: str | None = None,
                     joined: bool = False) -> dict:
        now = time.time()
        with self._lock:
            existing = self._db.execute("SELECT * FROM guilds WHERE guild_id = ?",
                                        (str(guild_id),)).fetchone()
            if existing is None:
                self._db.execute(
                    "INSERT INTO guilds (guild_id, name, status, max_tier, joined_at, "
                    "registered_by, registered_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                    (str(guild_id), name, status or "pending", max_tier, now if joined else None,
                     registered_by, now if registered_by else None, now))
            else:
                self._db.execute(
                    "UPDATE guilds SET name = COALESCE(?, name), status = COALESCE(?, status), "
                    "max_tier = COALESCE(?, max_tier), joined_at = CASE WHEN ? THEN ? ELSE "
                    "joined_at END, registered_by = COALESCE(?, registered_by), registered_at = "
                    "CASE WHEN ? IS NOT NULL THEN ? ELSE registered_at END, updated_at = ? "
                    "WHERE guild_id = ?",
                    (name, status, max_tier, joined, now, registered_by, registered_by, now, now,
                     str(guild_id)))
        found = self.guild(guild_id)
        assert found is not None
        return found

    def set_guild_config(self, guild_id: str, config: dict, *, expect_version: int | None = None) -> int:
        """Replace a server's runtime overlay; returns the new version. With
        ``expect_version`` the write fails (returns -1) if someone changed it meanwhile."""
        with self._lock:
            row = self._db.execute("SELECT config_version FROM guilds WHERE guild_id = ?",
                                   (str(guild_id),)).fetchone()
            if row is None:
                raise KeyError(guild_id)
            if expect_version is not None and row[0] != expect_version:
                return -1
            version = row[0] + 1
            self._db.execute("UPDATE guilds SET config = ?, config_version = ?, updated_at = ? "
                             "WHERE guild_id = ?", (json.dumps(config, ensure_ascii=False),
                                                    version, time.time(), str(guild_id)))
            return version

    # -- audit and events -------------------------------------------------------------

    def audit(self, actor: str, action: str, *, guild_id: str | None = None,
              target: str | None = None, detail: Any = None) -> int:
        with self._lock:
            cursor = self._db.execute(
                "INSERT INTO admin_audit (ts, actor, action, guild_id, target, detail) "
                "VALUES (?,?,?,?,?,?)", (time.time(), actor, action, guild_id, target,
                                         json.dumps(detail, ensure_ascii=False, default=str)
                                         if detail is not None else None))
            return int(cursor.lastrowid or 0)

    def audit_entries(self, *, since: float | None = None, guild_id: str | None = None,
                      actor: str | None = None, limit: int = 100) -> list[dict]:
        clauses, args = ["1 = 1"], []
        if since is not None:
            clauses.append("ts >= ?")
            args.append(since)
        if guild_id:
            clauses.append("guild_id = ?")
            args.append(guild_id)
        if actor:
            clauses.append("actor = ?")
            args.append(actor)
        rows = self._all(f"SELECT * FROM admin_audit WHERE {' AND '.join(clauses)} "
                         f"ORDER BY id DESC LIMIT ?", *args, limit)
        out = []
        for row in rows:
            item = dict(row)
            item["detail"] = json.loads(item["detail"]) if item["detail"] else None
            out.append(item)
        return out

    def add_event(self, topic: str, type_: str, data: dict, guild_id: str | None = None) -> int:
        with self._lock:
            cursor = self._db.execute(
                "INSERT INTO events (ts, topic, type, guild_id, data) VALUES (?,?,?,?,?)",
                (time.time(), topic, type_, guild_id,
                 json.dumps(data, ensure_ascii=False, default=str)))
            seq = int(cursor.lastrowid or 0)
            if seq % 1000 == 0:  # keep the table bounded
                self._db.execute("DELETE FROM events WHERE seq < ?", (seq - 20000,))
            return seq

    def events_after(self, seq: int, topics: Iterable[str] | None = None,
                     limit: int = 500) -> list[dict]:
        topics = list(topics or [])
        clause = f"AND topic IN ({', '.join('?' for _ in topics)})" if topics else ""
        rows = self._all(f"SELECT * FROM events WHERE seq > ? {clause} ORDER BY seq LIMIT ?",
                         seq, *topics, limit)
        out = []
        for row in rows:
            item = dict(row)
            item["data"] = json.loads(item["data"])
            out.append(item)
        return out

    def last_event_seq(self) -> int:
        row = self._one("SELECT MAX(seq) AS seq FROM events")
        return int(row["seq"] or 0) if row else 0

    # -- usage ------------------------------------------------------------------------

    def add_usage(self, **row: Any) -> None:
        row.setdefault("ts", time.time())
        columns = ", ".join(row)
        self._run(f"INSERT INTO usage ({columns}) VALUES ({', '.join('?' for _ in row)})",
                  *row.values())

    def usage_since(self, since: float, *, guild_id: str | None = None,
                    user_id: str | None = None) -> dict:
        clauses, args = ["ts >= ?"], [since]
        if guild_id is not None:
            clauses.append("guild_id = ?")
            args.append(guild_id)
        if user_id is not None:
            clauses.append("user_id = ?")
            args.append(user_id)
        row = self._one(f"SELECT COUNT(DISTINCT session_id) AS sessions, COUNT(*) AS calls, "
                        f"COALESCE(SUM(cost), 0) AS cost, COALESCE(SUM(input), 0) AS input, "
                        f"COALESCE(SUM(output), 0) AS output FROM usage "
                        f"WHERE {' AND '.join(clauses)}", *args)
        return dict(row) if row else {"sessions": 0, "calls": 0, "cost": 0.0}

    def usage_report(self, *, since: float, until: float | None = None,
                     guild_id: str | None = None, group_by: str = "guild") -> list[dict]:
        column = {"guild": "guild_id", "user": "user_id", "model": "model",
                  "day": "date(ts, 'unixepoch')", "tier": "tier"}[group_by]
        clauses, args = ["ts >= ?"], [since]
        if until is not None:
            clauses.append("ts < ?")
            args.append(until)
        if guild_id is not None:
            clauses.append("guild_id = ?")
            args.append(guild_id)
        rows = self._all(f"SELECT {column} AS key, COUNT(*) AS calls, "
                         f"COUNT(DISTINCT session_id) AS sessions, SUM(input) AS input, "
                         f"SUM(output) AS output, SUM(cache_read) AS cache_read, "
                         f"SUM(cost) AS cost FROM usage WHERE {' AND '.join(clauses)} "
                         f"GROUP BY key ORDER BY cost DESC", *args)
        return [dict(r) for r in rows]

    # -- jobs -----------------------------------------------------------------------

    def create_job(self, job: dict) -> dict:
        now = time.time()
        row = {**job, "created_at": now, "updated_at": now}
        columns = ", ".join(row)
        self._run(f"INSERT INTO jobs ({columns}) VALUES ({', '.join('?' for _ in row)})",
                  *row.values())
        created = self.job(row["id"])
        assert created is not None
        return created

    def job(self, job_id: str) -> dict | None:
        row = self._one("SELECT * FROM jobs WHERE id = ?", job_id)
        return dict(row) if row else None

    def jobs(self, *, guild_id: str | None = None, status: str | None = None,
             limit: int = 200) -> list[dict]:
        clauses, args = ["1 = 1"], []
        if guild_id:
            clauses.append("guild_id = ?")
            args.append(guild_id)
        if status:
            clauses.append("status = ?")
            args.append(status)
        return [dict(r) for r in self._all(
            f"SELECT * FROM jobs WHERE {' AND '.join(clauses)} ORDER BY next_run_at IS NULL, "
            f"next_run_at LIMIT ?", *args, limit)]

    def update_job(self, job_id: str, **values: object) -> None:
        values["updated_at"] = time.time()
        assignments = ", ".join(f"{k} = ?" for k in values)
        self._run(f"UPDATE jobs SET {assignments} WHERE id = ?", *values.values(), job_id)

    def delete_job(self, job_id: str) -> bool:
        with self._lock:
            self._db.execute("DELETE FROM job_runs WHERE job_id = ?", (job_id,))
            return self._db.execute("DELETE FROM jobs WHERE id = ?", (job_id,)).rowcount > 0

    def claim_due_jobs(self, now: float, next_times: dict[str, float | None] | None = None) -> list[dict]:
        """Active jobs due at ``now``; their ``next_run_at`` is cleared so a second
        claim cannot take them (the runner sets the next time after computing it)."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                rows = [dict(r) for r in self._db.execute(
                    "SELECT * FROM jobs WHERE status = 'active' AND next_run_at IS NOT NULL "
                    "AND next_run_at <= ? ORDER BY next_run_at", (now,)).fetchall()]
                for row in rows:
                    self._db.execute("UPDATE jobs SET next_run_at = NULL, updated_at = ? "
                                     "WHERE id = ?", (now, row["id"]))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return rows

    def next_job_time(self) -> float | None:
        row = self._one("SELECT MIN(next_run_at) AS t FROM jobs WHERE status = 'active'")
        return float(row["t"]) if row and row["t"] is not None else None

    def count_jobs(self, guild_id: str | None) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM jobs WHERE guild_id IS ? AND status IN "
                        "('active', 'paused', 'pending_confirm')", guild_id)
        return int(row["n"]) if row else 0

    def add_run(self, run: dict) -> None:
        columns = ", ".join(run)
        self._run(f"INSERT OR IGNORE INTO job_runs ({columns}) VALUES "
                  f"({', '.join('?' for _ in run)})", *run.values())

    def update_run(self, run_id: str, **values: object) -> None:
        assignments = ", ".join(f"{k} = ?" for k in values)
        self._run(f"UPDATE job_runs SET {assignments} WHERE id = ?", *values.values(), run_id)

    def runs(self, job_id: str, limit: int = 50) -> list[dict]:
        return [dict(r) for r in self._all(
            "SELECT * FROM job_runs WHERE job_id = ? ORDER BY scheduled_for DESC LIMIT ?",
            job_id, limit)]

    def running(self, job_id: str) -> bool:
        row = self._one("SELECT 1 FROM job_runs WHERE job_id = ? AND started_at IS NOT NULL AND "
                        "finished_at IS NULL LIMIT 1", job_id)
        return row is not None

    def close(self) -> None:
        with self._lock:
            self._db.close()
