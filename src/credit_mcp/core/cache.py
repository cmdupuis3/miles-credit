"""The RunCache: SQLite in WAL mode, safe to share between processes (a stdio MCP and the studio).

Concurrency rules:

- WAL journal, ``busy_timeout``, and every write transaction opened with ``BEGIN IMMEDIATE`` so two processes
  queue on the write lock instead of failing with ``SQLITE_BUSY`` on a read→write upgrade.
- Remote events are stored with ``UNIQUE(run_id, file, off)`` (CONTRACTS "Processes and ownership"), so applying the
  same delta twice — a retried sync, overlapping sync and follow deliveries, or two processes — never duplicates an
  event. (Events without an ``off`` fall back to a content hash.)
- Local ``seq`` is the AUTOINCREMENT rowid of ``events``: monotonic across both processes.

Within a process one connection is shared under an RLock (the calls are short); callers run on the event loop.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
  run_id TEXT PRIMARY KEY,
  host TEXT NOT NULL,
  ledger TEXT,
  run_json TEXT,
  snapshot TEXT,
  state TEXT,
  kind TEXT,
  created TEXT,
  removed INTEGER NOT NULL DEFAULT 0,
  missing INTEGER NOT NULL DEFAULT 0,
  as_of TEXT,
  synced_at REAL,
  csv_columns TEXT,
  first_seen REAL,
  finalized INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS runs_host ON runs(host);
CREATE TABLE IF NOT EXISTS jobs(
  run_id TEXT NOT NULL,
  job_id TEXT NOT NULL,
  job_key TEXT,
  idx INTEGER,
  state TEXT,
  info TEXT,
  updated_at TEXT,
  PRIMARY KEY(run_id, job_id)
);
CREATE TABLE IF NOT EXISTS cursors(
  run_id TEXT PRIMARY KEY,
  cursor TEXT
);
CREATE TABLE IF NOT EXISTS hosts(
  host TEXT PRIMARY KEY,
  ledger_offset INTEGER NOT NULL DEFAULT 0,
  as_of TEXT,
  last_ok REAL,
  last_error TEXT,
  last_error_code TEXT,
  last_error_at REAL
);
CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT,
  host TEXT,
  ts TEXT,
  type TEXT NOT NULL,
  src TEXT,
  data TEXT,
  file TEXT,
  off INTEGER,
  job_key TEXT,
  dedupe TEXT UNIQUE
);
CREATE UNIQUE INDEX IF NOT EXISTS events_origin ON events(run_id, file, off);
CREATE INDEX IF NOT EXISTS events_run ON events(run_id, seq);
CREATE INDEX IF NOT EXISTS events_type ON events(type, seq);
CREATE INDEX IF NOT EXISTS events_run_type ON events(run_id, type, seq);
CREATE TABLE IF NOT EXISTS csv_rows(
  run_id TEXT NOT NULL,
  idx INTEGER NOT NULL,
  row TEXT,
  PRIMARY KEY(run_id, idx)
);
CREATE TABLE IF NOT EXISTS log_tails(
  run_id TEXT NOT NULL,
  job_key TEXT NOT NULL,
  path TEXT,
  text TEXT,
  current_frame TEXT,
  frame_at TEXT,
  offset INTEGER,
  updated_at TEXT,
  PRIMARY KEY(run_id, job_key)
);
CREATE TABLE IF NOT EXISTS plans(
  plan_id TEXT PRIMARY KEY,
  host TEXT,
  plan TEXT,
  created_at REAL,
  expires_at REAL
);
CREATE TABLE IF NOT EXISTS kv(
  key TEXT PRIMARY KEY,
  value TEXT,
  updated_at REAL
);
CREATE TABLE IF NOT EXISTS activity(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at REAL NOT NULL,
  actor TEXT NOT NULL,
  kind TEXT NOT NULL,
  key TEXT,
  text TEXT NOT NULL,
  run_id TEXT,
  save_loc TEXT,
  path TEXT,
  host TEXT,
  data TEXT,
  count INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS activity_actor ON activity(actor, id);
"""

ACTIVITY_KEEP = 2000
ACTIVITY_COALESCE_S = 900.0

LOG_TAIL_KEEP = 256 * 1024


def _j(obj: Any) -> str | None:
    return None if obj is None else json.dumps(obj, separators=(",", ":"), sort_keys=True, default=str)


def _l(text: str | None) -> Any:
    return None if text is None else json.loads(text)


def event_dedupe_key(run_id: str, ev: dict[str, Any]) -> str:
    h = hashlib.sha1()
    h.update(
        _j([run_id, ev.get("file"), ev.get("ts"), ev.get("type"), ev.get("src"), ev.get("data")]).encode()  # type: ignore[union-attr]
    )
    return h.hexdigest()


def job_key_of(ev: dict[str, Any]) -> str | None:
    f = ev.get("file") or ""
    for suffix in (".proc.jsonl", ".script.jsonl"):
        if f.endswith(suffix):
            return f[: -len(suffix)]
    src = ev.get("src") or {}
    job = src.get("job") if isinstance(src, dict) else None
    if job:
        return str(job).split(".", 1)[0]
    data = ev.get("data") or {}
    if isinstance(data, dict) and data.get("job_key"):
        return str(data["job_key"])
    return None


class Cache:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._depth = 0
        self.conn = sqlite3.connect(str(self.path), timeout=30, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=5000")
        for _ in range(50):
            try:
                self.conn.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError:  # pragma: no cover - another process holds the lock
                time.sleep(0.1)
        self.conn.execute("PRAGMA synchronous=NORMAL")
        # The cache holds copies of logs and configs, so only this user may read it (WAL/SHM included).
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        for suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(f"{self.path}{suffix}", 0o600)
            except OSError:
                pass
        with self.tx() as c:
            for stmt in SCHEMA.split(";"):
                if stmt.strip():
                    c.execute(stmt)
            cols = {r[1] for r in c.execute("PRAGMA table_info(runs)").fetchall()}
            if "finalized" not in cols:
                c.execute("ALTER TABLE runs ADD COLUMN finalized INTEGER NOT NULL DEFAULT 0")
            row = c.execute("SELECT value FROM kv WHERE key='schema_version'").fetchone()
            if row is None:
                c.execute(
                    "INSERT INTO kv(key, value, updated_at) VALUES('schema_version', ?, ?)",
                    (str(SCHEMA_VERSION), time.time()),
                )

    def close(self) -> None:
        with self._lock:
            with contextlib.suppress(Exception):
                self.conn.close()

    # ---- transactions ----------------------------------------------------
    @contextlib.contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """A write transaction (``BEGIN IMMEDIATE``). Re-entrant within one thread."""
        with self._lock:
            if self._depth:
                self._depth += 1
                try:
                    yield self.conn
                finally:
                    self._depth -= 1
                return
            self.conn.execute("BEGIN IMMEDIATE")
            self._depth = 1
            try:
                yield self.conn
            except BaseException:
                self._depth = 0
                self.conn.execute("ROLLBACK")
                raise
            else:
                self._depth = 0
                self.conn.execute("COMMIT")

    def _q(self, sql: str, args: tuple | list = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, args).fetchall()

    def _q1(self, sql: str, args: tuple | list = ()) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute(sql, args).fetchone()

    # ---- kv --------------------------------------------------------------
    def kv_get(self, key: str, default: Any = None) -> Any:
        row = self._q1("SELECT value FROM kv WHERE key=?", (key,))
        return default if row is None else _l(row["value"])

    def kv_get_with_time(self, key: str) -> tuple[Any, float | None]:
        row = self._q1("SELECT value, updated_at FROM kv WHERE key=?", (key,))
        return (None, None) if row is None else (_l(row["value"]), row["updated_at"])

    def kv_set(self, key: str, value: Any) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO kv(key, value, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, _j(value), time.time()),
            )

    # ---- activity (CREDIT Studio's log of what the user and agents did; CONTRACTS "Activity log and focus") --
    def add_activity(self, actor: str, kind: str, key: str, text: str, refs: dict[str, Any], data: dict[str, Any],
                     now: float, no_coalesce_upto: int = 0) -> int:  # fmt: skip
        """Append an entry, or bump the newest one when it is the same (actor, key) within ACTIVITY_COALESCE_S.
        An entry with id <= ``no_coalesce_upto`` (already read by an agent) is never updated, so a change after
        the read shows up as new."""
        with self.tx() as c:
            last = c.execute("SELECT id, actor, key, at FROM activity ORDER BY id DESC LIMIT 1").fetchone()
            if (last is not None and last["actor"] == actor and last["key"] == key and last["id"] > no_coalesce_upto
                    and now - last["at"] <= ACTIVITY_COALESCE_S):  # fmt: skip
                c.execute("UPDATE activity SET at=?, text=?, data=?, count=count+1 WHERE id=?",
                          (now, text, _j(data), last["id"]))  # fmt: skip
                return int(last["id"])
            cur = c.execute(
                "INSERT INTO activity(at, actor, kind, key, text, run_id, save_loc, path, host, data) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (now, actor, kind, key, text, refs.get("run_id"), refs.get("save_loc"), refs.get("path"),
                 refs.get("host"), _j(data)),
            )  # fmt: skip
            new_id = int(cur.lastrowid or 0)
            c.execute("DELETE FROM activity WHERE id <= ?", (new_id - ACTIVITY_KEEP,))
            return new_id

    @staticmethod
    def _activity_row(r: sqlite3.Row) -> dict[str, Any]:
        d = dict(r)
        d.pop("key", None)
        d["data"] = _l(d["data"]) or {}
        return d

    def activity_after(self, after: int, actor: str | None = None) -> list[dict[str, Any]]:
        """Entries with id > ``after``, oldest first."""
        sql, args = "SELECT * FROM activity WHERE id > ?", [after]
        if actor:
            sql, args = sql + " AND actor = ?", [*args, actor]
        return [self._activity_row(r) for r in self._q(sql + " ORDER BY id", args)]

    def activity_page(self, limit: int = 200, before: int | None = None) -> list[dict[str, Any]]:
        """The newest entries (below ``before``), newest first."""
        sql, args = "SELECT * FROM activity", []
        if before is not None:
            sql, args = sql + " WHERE id < ?", [before]
        return [self._activity_row(r) for r in self._q(sql + " ORDER BY id DESC LIMIT ?", [*args, limit])]

    # ---- hosts -----------------------------------------------------------
    def host_state(self, host: str) -> dict[str, Any]:
        row = self._q1("SELECT * FROM hosts WHERE host=?", (host,))
        if row is None:
            return {"host": host, "ledger_offset": 0, "as_of": None, "last_ok": None, "last_error": None,
                    "last_error_code": None, "last_error_at": None}  # fmt: skip
        return dict(row)

    def _ensure_host(self, c: sqlite3.Connection, host: str) -> None:
        c.execute("INSERT OR IGNORE INTO hosts(host) VALUES(?)", (host,))

    def set_host_ok(self, host: str, ledger_offset: int | None, as_of: str | None, ledger_reset: bool = False) -> None:
        """Record a successful sync. The ledger offset only moves forward, except after ``ledger_reset``
        (remote-protocol.md "The ledger")."""
        with self.tx() as c:
            self._ensure_host(c, host)
            if ledger_offset is not None:
                if ledger_reset:
                    c.execute("UPDATE hosts SET ledger_offset=? WHERE host=?", (ledger_offset, host))
                else:
                    c.execute("UPDATE hosts SET ledger_offset=MAX(ledger_offset, ?) WHERE host=?",
                              (ledger_offset, host))  # fmt: skip
            c.execute(
                "UPDATE hosts SET as_of=COALESCE(?, as_of), last_ok=?, last_error=NULL, last_error_code=NULL "
                "WHERE host=?",
                (as_of, time.time(), host),
            )

    def set_host_error(self, host: str, code: str, message: str) -> None:
        with self.tx() as c:
            self._ensure_host(c, host)
            c.execute(
                "UPDATE hosts SET last_error=?, last_error_code=?, last_error_at=? WHERE host=?",
                (message, code, time.time(), host),
            )

    # ---- runs ------------------------------------------------------------
    def upsert_ledger_entry(self, host: str, entry: dict[str, Any]) -> str:
        """Apply one ledger line. Returns 'new', 'removed', or 'known'."""
        run_id = entry.get("run_id")
        if not run_id:
            return "known"
        with self.tx() as c:
            row = c.execute("SELECT run_id, removed FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if entry.get("removed"):
                if row is not None:
                    c.execute("UPDATE runs SET removed=1 WHERE run_id=?", (run_id,))
                else:
                    c.execute(
                        "INSERT INTO runs(run_id, host, removed, first_seen) VALUES(?,?,1,?)",
                        (run_id, host, time.time()),
                    )
                return "removed"
            if row is None:
                c.execute(
                    "INSERT INTO runs(run_id, host, ledger, kind, created, first_seen) VALUES(?,?,?,?,?,?)",
                    (run_id, host, _j(entry), entry.get("kind"), entry.get("created"), time.time()),
                )
                return "new"
            c.execute("UPDATE runs SET ledger=COALESCE(ledger, ?) WHERE run_id=?", (_j(entry), run_id))
            return "known"

    def ensure_run(self, host: str, run_id: str) -> bool:
        """Make sure a row exists (e.g. a run seen in a follow frame before its ledger line). True if new."""
        with self.tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO runs(run_id, host, first_seen) VALUES(?,?,?)", (run_id, host, time.time())
            )
            return cur.rowcount > 0

    def run_row(self, run_id: str) -> dict[str, Any] | None:
        row = self._q1("SELECT * FROM runs WHERE run_id=?", (run_id,))
        if row is None:
            return None
        d = dict(row)
        d["ledger"] = _l(d["ledger"])
        d["run_json"] = _l(d["run_json"])
        d["snapshot"] = _l(d["snapshot"])
        d["csv_columns"] = _l(d["csv_columns"])
        return d

    def run_rows(self, host: str | None = None, include_removed: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT run_id FROM runs WHERE 1=1"
        args: list[Any] = []
        if host:
            sql += " AND host=?"
            args.append(host)
        if not include_removed:
            sql += " AND removed=0"
        sql += " ORDER BY COALESCE(created, '') DESC, run_id DESC"
        out = []
        for r in self._q(sql, args):
            d = self.run_row(r["run_id"])
            if d is not None:
                out.append(d)
        return out

    def run_ids(self, host: str | None = None, include_removed: bool = False) -> list[str]:
        sql = "SELECT run_id FROM runs WHERE 1=1"
        args: list[Any] = []
        if host:
            sql += " AND host=?"
            args.append(host)
        if not include_removed:
            sql += " AND removed=0"
        return [r["run_id"] for r in self._q(sql, args)]

    def set_run_json(self, run_id: str, run_json: dict[str, Any]) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE runs SET run_json=?, kind=COALESCE(?, kind), created=COALESCE(?, created) WHERE run_id=?",
                (_j(run_json), run_json.get("kind"), run_json.get("created"), run_id),
            )

    def set_finalized(self, run_id: str, finalized: bool = True) -> None:
        with self.tx() as c:
            c.execute("UPDATE runs SET finalized=? WHERE run_id=?", (1 if finalized else 0, run_id))

    def has_child(self, run_id: str) -> bool:
        """True when another known run names this one as its ``parent_run_id`` (remote-protocol.md "Run state")."""
        needle = f'%"parent_run_id":{json.dumps(run_id)}%'
        r = self._q1("SELECT 1 FROM runs WHERE run_id<>? AND (ledger LIKE ? OR run_json LIKE ?) LIMIT 1",
                     (run_id, needle, needle))  # fmt: skip
        return r is not None

    def csv_count(self, run_id: str) -> int:
        r = self._q1("SELECT COUNT(*) AS n FROM csv_rows WHERE run_id=?", (run_id,))
        return int(r["n"]) if r else 0

    def set_missing(self, run_id: str, missing: bool) -> None:
        with self.tx() as c:
            c.execute("UPDATE runs SET missing=? WHERE run_id=?", (1 if missing else 0, run_id))

    def touch_run(self, run_id: str, as_of: str | None) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE runs SET as_of=COALESCE(?, as_of), synced_at=? WHERE run_id=?", (as_of, time.time(), run_id)
            )

    def set_snapshot(self, run_id: str, snapshot: dict[str, Any]) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE runs SET snapshot=?, state=? WHERE run_id=?", (_j(snapshot), snapshot.get("state"), run_id)
            )

    # ---- cursors ---------------------------------------------------------
    def get_cursor(self, run_id: str) -> Any:
        row = self._q1("SELECT cursor FROM cursors WHERE run_id=?", (run_id,))
        return None if row is None else _l(row["cursor"])

    def set_cursor(
        self,
        run_id: str,
        cursor: Any,
        merge: bool = True,
        reset_csv: bool = False,
        reset_logs: list[str] | None = None,
    ) -> Any:
        """Store a run cursor, merged (max per key, CONTRACTS "Sync and follow") with the stored one. Returns what was
        stored.

        A delta that reset the CSV or a log (the file shrank or was rewritten) carries a *smaller* cursor that must
        win over the stored one, or every later sync would see the shrink again; ``reset_csv``/``reset_logs`` say so.
        """
        from .cursors import merge_cursors

        new = cursor
        with self.tx() as c:
            if merge:
                row = c.execute("SELECT cursor FROM cursors WHERE run_id=?", (run_id,)).fetchone()
                if row is not None:
                    cursor = merge_cursors(_l(row["cursor"]), cursor)
                    if isinstance(cursor, dict) and isinstance(new, dict):
                        if reset_csv and "csv" in new:
                            cursor["csv"] = new["csv"]
                        for jk in reset_logs or []:
                            if jk in (new.get("logs") or {}):
                                cursor.setdefault("logs", {})[jk] = new["logs"][jk]
            c.execute(
                "INSERT INTO cursors(run_id, cursor) VALUES(?,?) ON CONFLICT(run_id) DO UPDATE SET cursor=excluded.cursor",
                (run_id, _j(cursor)),
            )
        return cursor

    # ---- jobs ------------------------------------------------------------
    def set_job_state(self, run_id: str, job_id: str, info: dict[str, Any], as_of: str | None) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO jobs(run_id, job_id, state, info, updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(run_id, job_id) DO UPDATE SET state=excluded.state, info=excluded.info, "
                "updated_at=excluded.updated_at",
                (run_id, job_id, info.get("state"), _j(info), as_of),
            )

    def set_job_meta(self, run_id: str, job_id: str, job_key: str | None, idx: int | None) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO jobs(run_id, job_id, job_key, idx) VALUES(?,?,?,?) "
                "ON CONFLICT(run_id, job_id) DO UPDATE SET job_key=COALESCE(excluded.job_key, job_key), "
                "idx=COALESCE(excluded.idx, idx)",
                (run_id, job_id, job_key, idx),
            )

    def jobs(self, run_id: str) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for r in self._q("SELECT * FROM jobs WHERE run_id=? ORDER BY idx", (run_id,)):
            info = _l(r["info"]) or {}
            out[r["job_id"]] = {**info, "_updated_at": r["updated_at"]}
        return out

    # ---- events ----------------------------------------------------------
    def insert_event(
        self,
        run_id: str | None,
        host: str | None,
        ev: dict[str, Any],
        dedupe: bool = True,
    ) -> int | None:
        """Insert one event; returns its seq, or None when it was already present."""
        typ = str(ev.get("type") or "unknown")
        off = ev.get("off")
        off = int(off) if isinstance(off, (int, float)) and not isinstance(off, bool) else None
        key = event_dedupe_key(run_id or "", ev) if dedupe and off is None and ev.get("file") else None
        jk = job_key_of(ev)
        with self.tx() as c:
            if typ == "log.frame":
                c.execute(
                    "DELETE FROM events WHERE run_id IS ? AND type='log.frame' AND job_key IS ?", (run_id, jk)
                )
            cur = c.execute(
                "INSERT OR IGNORE INTO events(run_id, host, ts, type, src, data, file, off, job_key, dedupe) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id, host, ev.get("ts"), typ, _j(ev.get("src")), _j(ev.get("data") or {}),
                    ev.get("file"), off, jk, key,
                ),  # fmt: skip
            )
            if cur.rowcount == 0:
                return None
            return int(cur.lastrowid)

    @staticmethod
    def _event_row(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "seq": r["seq"],
            "run_id": r["run_id"],
            "host": r["host"],
            "ts": r["ts"],
            "type": r["type"],
            "src": _l(r["src"]),
            "data": _l(r["data"]) or {},
            "file": r["file"],
            "off": r["off"],
            "job_key": r["job_key"],
        }

    def events_after(
        self,
        after: int = 0,
        run_ids: list[str] | None = None,
        types: list[str] | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM events WHERE seq>?"
        args: list[Any] = [after]
        if run_ids:
            sql += f" AND run_id IN ({','.join('?' * len(run_ids))})"
            args += list(run_ids)
        if types:
            sql += f" AND type IN ({','.join('?' * len(types))})"
            args += list(types)
        sql += " ORDER BY seq LIMIT ?"
        args.append(int(limit))
        return [self._event_row(r) for r in self._q(sql, args)]

    def events_of(
        self,
        run_id: str,
        types: list[str] | None = None,
        limit: int | None = None,
        newest_first: bool = False,
        job_key: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM events WHERE run_id=?"
        args: list[Any] = [run_id]
        if types:
            sql += f" AND type IN ({','.join('?' * len(types))})"
            args += list(types)
        if job_key is not None:
            sql += " AND job_key=?"
            args.append(job_key)
        sql += " ORDER BY seq DESC" if newest_first else " ORDER BY seq"
        if limit:
            sql += " LIMIT ?"
            args.append(int(limit))
        return [self._event_row(r) for r in self._q(sql, args)]

    def checkpoint_epoch(self, host: str, path: str, before: str | None) -> int | None:
        """The epoch of the newest ``checkpoint.saved`` of *path* by any run on *host* at or before *before* (a
        timestamp; None: any time): which epoch a rollout loaded."""
        needle = json.dumps(path)  # as _j stores it, quotes included
        sql = "SELECT ts, data FROM events WHERE type='checkpoint.saved' AND host=? AND instr(data, ?) > 0"
        args: list[Any] = [host, needle]
        if before:
            sql += " AND ts<=?"
            args.append(before)
        for r in self._q(sql + " ORDER BY ts DESC", args):
            d = _l(r["data"]) or {}
            epoch = d.get("epoch")
            if d.get("path") == path and isinstance(epoch, (int, float)) and not isinstance(epoch, bool):
                return int(epoch)
        return None

    def last_event(self, run_id: str, typ: str, job_key: str | None = None) -> dict[str, Any] | None:
        evs = self.events_of(run_id, [typ], limit=1, newest_first=True, job_key=job_key)
        return evs[0] if evs else None

    def proc_summary(self, run_id: str) -> dict[str, dict[str, Any]]:
        """Per job_key: last proc event ts, last ``alive`` ts, first ``process.started`` ts, event count."""
        rows = self._q(
            "SELECT job_key, MAX(ts) AS last_ts, MAX(CASE WHEN type='alive' THEN ts END) AS last_alive, "
            "MIN(CASE WHEN type='process.started' THEN ts END) AS started, COUNT(*) AS n "
            "FROM events WHERE run_id=? AND file LIKE '%.proc.jsonl' GROUP BY job_key",
            (run_id,),
        )
        return {r["job_key"]: dict(r) for r in rows if r["job_key"] is not None}

    def max_seq(self, run_id: str | None = None) -> int:
        if run_id:
            r = self._q1("SELECT MAX(seq) AS m FROM events WHERE run_id=?", (run_id,))
        else:
            r = self._q1("SELECT MAX(seq) AS m FROM events")
        return int(r["m"] or 0) if r else 0

    def count_events(self, run_id: str | None = None, typ: str | None = None) -> int:
        sql = "SELECT COUNT(*) AS n FROM events WHERE 1=1"
        args: list[Any] = []
        if run_id:
            sql += " AND run_id=?"
            args.append(run_id)
        if typ:
            sql += " AND type=?"
            args.append(typ)
        r = self._q1(sql, args)
        return int(r["n"]) if r else 0

    # ---- csv -------------------------------------------------------------
    def apply_csv(self, run_id: str, delta: dict[str, Any]) -> None:
        columns = delta.get("columns") or []
        rows = delta.get("rows") or []
        first = int(delta.get("first_row") or 0)
        with self.tx() as c:
            if delta.get("reset"):
                c.execute("DELETE FROM csv_rows WHERE run_id=?", (run_id,))
            if columns:
                c.execute("UPDATE runs SET csv_columns=? WHERE run_id=?", (_j(columns), run_id))
            for i, row in enumerate(rows):
                c.execute(
                    "INSERT OR REPLACE INTO csv_rows(run_id, idx, row) VALUES(?,?,?)", (run_id, first + i, _j(row))
                )

    def csv(self, run_id: str) -> tuple[list[str], list[list[Any]]]:
        run = self._q1("SELECT csv_columns FROM runs WHERE run_id=?", (run_id,))
        cols = _l(run["csv_columns"]) if run and run["csv_columns"] else []
        rows = [_l(r["row"]) for r in self._q("SELECT row FROM csv_rows WHERE run_id=? ORDER BY idx", (run_id,))]
        return cols or [], rows

    # ---- logs ------------------------------------------------------------
    def append_log(
        self,
        run_id: str,
        job_key: str,
        path: str | None,
        text: str,
        current_frame: str | None,
        offset: int | None,
        at: str | None,
        truncated: bool = False,
        keep: int = LOG_TAIL_KEEP,
    ) -> None:
        with self.tx() as c:
            row = c.execute(
                "SELECT text, current_frame, frame_at FROM log_tails WHERE run_id=? AND job_key=?", (run_id, job_key)
            ).fetchone()
            old = "" if row is None or truncated else (row["text"] or "")
            new = (old + text)[-keep:]
            frame = current_frame
            frame_at = at if current_frame else None
            c.execute(
                "INSERT OR REPLACE INTO log_tails(run_id, job_key, path, text, current_frame, frame_at, offset, "
                "updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (run_id, job_key, path, new, frame, frame_at, offset, at),
            )

    def log_tails(self, run_id: str) -> dict[str, dict[str, Any]]:
        return {
            r["job_key"]: dict(r)
            for r in self._q("SELECT * FROM log_tails WHERE run_id=? ORDER BY updated_at", (run_id,))
        }

    # ---- plans -----------------------------------------------------------
    def put_plan(self, plan_id: str, host: str, plan: dict[str, Any], expires_at: float) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM plans WHERE expires_at < ?", (time.time() - 86400,))
            c.execute(
                "INSERT OR REPLACE INTO plans(plan_id, host, plan, created_at, expires_at) VALUES(?,?,?,?,?)",
                (plan_id, host, _j(plan), time.time(), expires_at),
            )

    def get_plan(self, plan_id: str) -> dict[str, Any] | None:
        r = self._q1("SELECT * FROM plans WHERE plan_id=?", (plan_id,))
        if r is None:
            return None
        return {"plan_id": r["plan_id"], "host": r["host"], "plan": _l(r["plan"]), "expires_at": r["expires_at"]}

    def take_plan(self, plan_id: str) -> bool:
        """Atomically consume a plan (so two processes can't start it twice). True if this caller got it."""
        with self.tx() as c:
            cur = c.execute("DELETE FROM plans WHERE plan_id=?", (plan_id,))
            return cur.rowcount > 0
