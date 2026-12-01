"""Git-sync tables: project pairs, per-ref base snapshot, conflict branches, cache entries."""

import sqlite3
from dataclasses import dataclass

from airtap_sync.core.state import StateDb, utc_now

_SCHEMA = """
-- One row per pair of GitLab projects (one on each side). The numeric id names the
-- cache repository (cache/<id>.git). Pairs are matched by project IDs, not paths.
CREATE TABLE IF NOT EXISTS project_pair (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    a_id              INTEGER NOT NULL UNIQUE,
    b_id              INTEGER NOT NULL UNIQUE,
    a_path            TEXT NOT NULL,   -- last seen path_with_namespace on side a
    b_path            TEXT NOT NULL,
    a_default_branch  TEXT,            -- last seen default branch (changes are only reported)
    b_default_branch  TEXT,
    state             TEXT NOT NULL DEFAULT 'active',  -- 'active' | 'paused'
    paused_reason     TEXT,
    created_at        TEXT NOT NULL
);

-- The value of every ref the last time both sides were confirmed to agree on it.
CREATE TABLE IF NOT EXISTS ref_base (
    pair_id     INTEGER NOT NULL REFERENCES project_pair(id) ON DELETE CASCADE,
    ref         TEXT NOT NULL,         -- full name, e.g. refs/heads/main or refs/tags/v1
    sha         TEXT NOT NULL,
    -- Reserved for media (USB) mode: a value already sent to the other side but not yet
    -- confirmed by it. Unused in online mode.
    pending_sha TEXT,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (pair_id, ref)
);

-- Conflict branches the program created (refs/heads/airtap/conflict/...), with the
-- value it last pushed, so that it only ever deletes or updates its own value.
CREATE TABLE IF NOT EXISTS conflict_ref (
    pair_id    INTEGER NOT NULL REFERENCES project_pair(id) ON DELETE CASCADE,
    side       TEXT NOT NULL,          -- 'a' or 'b': the side that holds the conflict branch
    ref        TEXT NOT NULL,          -- full name of the conflict branch
    source_ref TEXT NOT NULL,          -- the regular branch that diverged
    sha        TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (pair_id, side, ref)
);

-- Size and recency of cache repositories, for LRU eviction.
CREATE TABLE IF NOT EXISTS cache_entry (
    pair_id    INTEGER PRIMARY KEY REFERENCES project_pair(id) ON DELETE CASCADE,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    last_used  TEXT NOT NULL,
    -- Pinned entries are never evicted (reserved: content not yet confirmed by the other side).
    pinned     INTEGER NOT NULL DEFAULT 0
);
"""


@dataclass(frozen=True, slots=True)
class ProjectPair:
    id: int
    a_id: int
    b_id: int
    a_path: str
    b_path: str
    a_default_branch: str | None
    b_default_branch: str | None
    state: str
    paused_reason: str | None

    @property
    def paused(self) -> bool:
        return self.state == "paused"


@dataclass(frozen=True, slots=True)
class ConflictRef:
    pair_id: int
    side: str
    ref: str
    source_ref: str
    sha: str


@dataclass(frozen=True, slots=True)
class CacheEntry:
    pair_id: int
    size_bytes: int
    last_used: str
    pinned: bool


def _pair(row: sqlite3.Row) -> ProjectPair:
    return ProjectPair(
        id=row["id"],
        a_id=row["a_id"],
        b_id=row["b_id"],
        a_path=row["a_path"],
        b_path=row["b_path"],
        a_default_branch=row["a_default_branch"],
        b_default_branch=row["b_default_branch"],
        state=row["state"],
        paused_reason=row["paused_reason"],
    )


class GitState:
    """Typed access to the git-sync tables of a ``StateDb``."""

    def __init__(self, db: StateDb) -> None:
        self.db = db
        db.add_schema(_SCHEMA)

    # -- project pairs ------------------------------------------------------

    def add_pair(
        self,
        a_id: int,
        b_id: int,
        a_path: str,
        b_path: str,
        a_default_branch: str | None = None,
        b_default_branch: str | None = None,
    ) -> int:
        with self.db.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO project_pair(a_id, b_id, a_path, b_path, a_default_branch, "
                "b_default_branch, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (a_id, b_id, a_path, b_path, a_default_branch, b_default_branch, utc_now()),
            )
        assert cur.lastrowid is not None
        return cur.lastrowid

    def get_pair(self, pair_id: int) -> ProjectPair | None:
        row = self.db.conn.execute("SELECT * FROM project_pair WHERE id = ?", (pair_id,)).fetchone()
        return None if row is None else _pair(row)

    def find_pair(self, *, a_id: int | None = None, b_id: int | None = None) -> ProjectPair | None:
        if (a_id is None) == (b_id is None):
            raise ValueError("exactly one of a_id and b_id is required")
        column, value = ("a_id", a_id) if a_id is not None else ("b_id", b_id)
        row = self.db.conn.execute(
            f"SELECT * FROM project_pair WHERE {column} = ?", (value,)
        ).fetchone()
        return None if row is None else _pair(row)

    def list_pairs(self) -> list[ProjectPair]:
        rows = self.db.conn.execute("SELECT * FROM project_pair ORDER BY id")
        return [_pair(r) for r in rows]

    def update_pair_observed(
        self,
        pair_id: int,
        *,
        a_path: str,
        b_path: str,
        a_default_branch: str | None,
        b_default_branch: str | None,
    ) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE project_pair SET a_path = ?, b_path = ?, a_default_branch = ?, "
                "b_default_branch = ? WHERE id = ?",
                (a_path, b_path, a_default_branch, b_default_branch, pair_id),
            )

    def set_pair_state(self, pair_id: int, state: str, reason: str | None = None) -> None:
        if state not in ("active", "paused"):
            raise ValueError(f"unknown pair state: {state}")
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE project_pair SET state = ?, paused_reason = ? WHERE id = ?",
                (state, reason if state == "paused" else None, pair_id),
            )

    def remove_pair(self, pair_id: int) -> None:
        """Delete a pair and, through foreign keys, its bases, conflicts and cache entry."""
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM project_pair WHERE id = ?", (pair_id,))

    # -- base snapshot ------------------------------------------------------

    def get_bases(self, pair_id: int) -> dict[str, str]:
        rows = self.db.conn.execute("SELECT ref, sha FROM ref_base WHERE pair_id = ?", (pair_id,))
        return {r["ref"]: r["sha"] for r in rows}

    def set_base(self, pair_id: int, ref: str, sha: str) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO ref_base(pair_id, ref, sha, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(pair_id, ref) DO UPDATE SET sha = excluded.sha, "
                "pending_sha = NULL, updated_at = excluded.updated_at",
                (pair_id, ref, sha, utc_now()),
            )

    def delete_base(self, pair_id: int, ref: str) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM ref_base WHERE pair_id = ? AND ref = ?", (pair_id, ref))

    # -- conflict branches --------------------------------------------------

    def get_conflict_refs(self, pair_id: int) -> list[ConflictRef]:
        rows = self.db.conn.execute(
            "SELECT * FROM conflict_ref WHERE pair_id = ? ORDER BY side, ref", (pair_id,)
        )
        return [
            ConflictRef(r["pair_id"], r["side"], r["ref"], r["source_ref"], r["sha"]) for r in rows
        ]

    def set_conflict_ref(
        self, pair_id: int, side: str, ref: str, source_ref: str, sha: str
    ) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO conflict_ref(pair_id, side, ref, source_ref, sha, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(pair_id, side, ref) DO UPDATE SET "
                "source_ref = excluded.source_ref, sha = excluded.sha, "
                "updated_at = excluded.updated_at",
                (pair_id, side, ref, source_ref, sha, utc_now()),
            )

    def delete_conflict_ref(self, pair_id: int, side: str, ref: str) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "DELETE FROM conflict_ref WHERE pair_id = ? AND side = ? AND ref = ?",
                (pair_id, side, ref),
            )

    # -- cache entries ------------------------------------------------------

    def touch_cache(self, pair_id: int, size_bytes: int | None = None) -> None:
        """Mark a cache repository as just used, optionally recording its new size."""
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO cache_entry(pair_id, size_bytes, last_used) VALUES (?, ?, ?) "
                "ON CONFLICT(pair_id) DO UPDATE SET last_used = excluded.last_used, "
                "size_bytes = COALESCE(?, size_bytes)",
                (pair_id, size_bytes or 0, utc_now("microseconds"), size_bytes),
            )

    def set_cache_pinned(self, pair_id: int, pinned: bool) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE cache_entry SET pinned = ? WHERE pair_id = ?", (int(pinned), pair_id)
            )

    def remove_cache_entry(self, pair_id: int) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM cache_entry WHERE pair_id = ?", (pair_id,))

    def list_cache_lru(self) -> list[CacheEntry]:
        """Cache entries, least recently used first."""
        rows = self.db.conn.execute("SELECT * FROM cache_entry ORDER BY last_used, pair_id")
        return [
            CacheEntry(r["pair_id"], r["size_bytes"], r["last_used"], bool(r["pinned"]))
            for r in rows
        ]

    def total_cache_size(self) -> int:
        row = self.db.conn.execute("SELECT COALESCE(SUM(size_bytes), 0) AS total FROM cache_entry")
        return int(row.fetchone()["total"])
