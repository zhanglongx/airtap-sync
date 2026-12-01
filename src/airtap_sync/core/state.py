"""SQLite state database: connection handling and the generic (non-git) tables.

Tables here: ``pair_meta`` (key/value: schema version and the identity of the
pairing), ``run`` and ``event``. Domain tables live next to the domain code
(``gitsync/state.py``) and are created through ``StateDb.add_schema``.

The database is used from a single thread; open one ``StateDb`` per thread if
that ever changes.
"""

import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Self

from airtap_sync.core.events import Event, Outcome

SCHEMA_VERSION = 1

_CORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS pair_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- One row per invocation of a command that does work (sync, baseline).
CREATE TABLE IF NOT EXISTS run (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    dry_run     INTEGER NOT NULL DEFAULT 0,
    version     TEXT NOT NULL,
    exit_code   INTEGER
);

-- Generic (side, subject, action, outcome, detail) records of a run.
CREATE TABLE IF NOT EXISTS event (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id  INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
    side    TEXT NOT NULL,
    subject TEXT NOT NULL,
    action  TEXT NOT NULL,
    outcome TEXT NOT NULL,
    detail  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS event_run ON event(run_id);
"""


class StateError(Exception):
    """The state database cannot be used (wrong pairing, newer schema, ...)."""


def utc_now(timespec: str = "seconds") -> str:
    return datetime.now(UTC).isoformat(timespec=timespec)


class StateDb:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        # isolation_level=None: transactions are controlled explicitly by transaction().
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(_CORE_SCHEMA)
        self._check_schema_version()

    def _check_schema_version(self) -> None:
        stored = self.get_meta("schema_version")
        if stored is None:
            self.set_meta("schema_version", str(SCHEMA_VERSION))
        elif int(stored) != SCHEMA_VERSION:
            raise StateError(
                f"状态库 {self.path} 的版本是 {stored}，本程序需要 {SCHEMA_VERSION}；"
                "请使用对应版本的程序，或重新执行 baseline 重建状态库"
            )

    def add_schema(self, script: str) -> None:
        """Create additional tables (the script must be idempotent)."""
        self.conn.executescript(script)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run a block atomically; nested use joins the outer transaction."""
        if self.conn.in_transaction:
            yield self.conn
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    # -- key/value metadata -------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM pair_meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else row["value"]

    def set_meta(self, key: str, value: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO pair_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def bind_pairing(self, side_a: str, side_b: str) -> str:
        """Record the identity of the pairing on first use and verify it afterwards.

        Returns the pairing id. Raises ``StateError`` if the database was created for
        other side names (renaming a side would orphan conflict branches and state).
        """
        stored_a, stored_b = self.get_meta("side_a"), self.get_meta("side_b")
        if stored_a is None or stored_b is None:
            with self.transaction():
                self.set_meta("side_a", side_a)
                self.set_meta("side_b", side_b)
                self.set_meta("pairing_id", uuid.uuid4().hex)
                self.set_meta("created_at", utc_now())
        elif (stored_a, stored_b) != (side_a, side_b):
            raise StateError(
                f"状态库属于 {stored_a} <-> {stored_b}，但配置里是 {side_a} <-> {side_b}；"
                "端的名字确定后不能修改（已有的冲突分支名里包含它们）"
            )
        pairing_id = self.get_meta("pairing_id")
        assert pairing_id is not None
        return pairing_id

    # -- runs and events ----------------------------------------------------

    def start_run(self, kind: str, version: str, dry_run: bool = False) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO run(kind, started_at, dry_run, version) VALUES (?, ?, ?, ?)",
                (kind, utc_now(), int(dry_run), version),
            )
        assert cur.lastrowid is not None
        return cur.lastrowid

    def record_event(self, run_id: int, event: Event) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO event(run_id, side, subject, action, outcome, detail) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, event.side, event.subject, event.action, event.outcome, event.detail),
            )

    def finish_run(self, run_id: int, exit_code: int) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE run SET finished_at = ?, exit_code = ? WHERE id = ?",
                (utc_now(), exit_code, run_id),
            )

    def last_run(
        self, kind: str | None = None, *, dry_run: bool | None = None
    ) -> sqlite3.Row | None:
        """The most recent run, optionally of one kind and/or only real (or only dry) runs."""
        where, params = [], []
        if kind is not None:
            where.append("kind = ?")
            params.append(kind)
        if dry_run is not None:
            where.append("dry_run = ?")
            params.append(int(dry_run))
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        return self.conn.execute(
            f"SELECT * FROM run{clause} ORDER BY id DESC LIMIT 1", params
        ).fetchone()

    def run_events(self, run_id: int) -> list[Event]:
        rows = self.conn.execute("SELECT * FROM event WHERE run_id = ? ORDER BY id", (run_id,))
        return [
            Event(r["side"], r["subject"], r["action"], Outcome(r["outcome"]), r["detail"])
            for r in rows
        ]

    # -- maintenance --------------------------------------------------------

    def backup(self, directory: Path, keep: int) -> Path:
        """Write a consistent copy into ``directory`` and keep only the newest ``keep`` copies."""
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
        target = directory / f"state-{stamp}.db"
        dest = sqlite3.connect(target)
        try:
            self.conn.backup(dest)
        finally:
            dest.close()
        for old in sorted(directory.glob("state-*.db"))[:-keep]:
            old.unlink(missing_ok=True)
        return target

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
