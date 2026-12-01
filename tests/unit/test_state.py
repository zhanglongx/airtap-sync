import sqlite3
from pathlib import Path

import pytest

from airtap_sync.core.events import Event, Outcome
from airtap_sync.core.state import SCHEMA_VERSION, StateDb, StateError
from airtap_sync.gitsync.state import GitState


@pytest.fixture
def db(tmp_path: Path):
    with StateDb(tmp_path / "data" / "state.db") as db:
        yield db


@pytest.fixture
def git(db: StateDb) -> GitState:
    return GitState(db)


def test_schema_version_is_recorded_and_checked(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    StateDb(path).close()
    with StateDb(path) as db:
        assert db.get_meta("schema_version") == str(SCHEMA_VERSION)
        db.set_meta("schema_version", "999")
    with pytest.raises(StateError, match="版本"):
        StateDb(path)


def test_pairing_identity_is_bound_on_first_use(db: StateDb) -> None:
    pairing_id = db.bind_pairing("office", "lab")
    assert len(pairing_id) == 32
    assert db.bind_pairing("office", "lab") == pairing_id
    with pytest.raises(StateError, match="名字确定后不能修改"):
        db.bind_pairing("office", "other")
    with pytest.raises(StateError):
        db.bind_pairing("lab", "office")  # swapped sides are a different pairing too


def test_transaction_commits_and_rolls_back(db: StateDb) -> None:
    with db.transaction():
        db.set_meta("k", "v1")
    assert db.get_meta("k") == "v1"
    with pytest.raises(RuntimeError), db.transaction():
        db.set_meta("k", "v2")
        raise RuntimeError("boom")
    assert db.get_meta("k") == "v1"


def test_nested_transaction_joins_outer(db: StateDb) -> None:
    with pytest.raises(RuntimeError), db.transaction():
        with db.transaction():
            db.set_meta("k", "inner")
        raise RuntimeError("boom")
    assert db.get_meta("k") is None


def test_runs_and_events_round_trip(db: StateDb) -> None:
    run_id = db.start_run("sync", "0.1.0", dry_run=True)
    events = [
        Event("office", "g/p refs/heads/main", "fast-forward", Outcome.PLANNED, "a..b"),
        Event("", "g/q", "push", Outcome.ERROR, "中文 detail"),
    ]
    for e in events:
        db.record_event(run_id, e)
    last = db.last_run()
    assert last is not None and last["id"] == run_id and last["dry_run"] == 1
    assert last["finished_at"] is None
    db.finish_run(run_id, 2)
    last = db.last_run("sync")
    assert last is not None and last["exit_code"] == 2 and last["finished_at"] is not None
    assert db.run_events(run_id) == events
    assert db.last_run("baseline") is None


def test_backup_keeps_only_the_newest(db: StateDb, tmp_path: Path) -> None:
    db.set_meta("k", "v")
    backups = tmp_path / "backups"
    made = [db.backup(backups, keep=2) for _ in range(4)]
    left = sorted(backups.glob("state-*.db"))
    assert left == sorted(made)[-2:]
    with sqlite3.connect(left[-1]) as copy:
        assert copy.execute("SELECT value FROM pair_meta WHERE key = 'k'").fetchone() == ("v",)


# -- git tables ---------------------------------------------------------------


def test_pairs_crud(git: GitState) -> None:
    pid = git.add_pair(10, 20, "g/p", "g/p", "main", "master")
    pair = git.get_pair(pid)
    assert pair is not None
    assert (pair.a_id, pair.b_id, pair.a_default_branch, pair.b_default_branch) == (
        10,
        20,
        "main",
        "master",
    )
    assert not pair.paused
    assert git.find_pair(a_id=10) == pair and git.find_pair(b_id=20) == pair
    assert git.find_pair(a_id=99) is None
    with pytest.raises(ValueError):
        git.find_pair()
    with pytest.raises(ValueError):
        git.find_pair(a_id=1, b_id=2)

    git.update_pair_observed(
        pid, a_path="g/renamed", b_path="g/p", a_default_branch="dev", b_default_branch="master"
    )
    updated = git.get_pair(pid)
    assert (
        updated is not None and updated.a_path == "g/renamed" and updated.a_default_branch == "dev"
    )

    git.set_pair_state(pid, "paused", "对端工程已删除")
    paused = git.get_pair(pid)
    assert paused is not None and paused.paused and paused.paused_reason == "对端工程已删除"
    git.set_pair_state(pid, "active", "ignored")
    resumed = git.get_pair(pid)
    assert resumed is not None and not resumed.paused and resumed.paused_reason is None
    with pytest.raises(ValueError):
        git.set_pair_state(pid, "weird")
    assert [p.id for p in git.list_pairs()] == [pid]


def test_a_project_can_only_be_in_one_pair(git: GitState) -> None:
    git.add_pair(1, 2, "x", "x")
    with pytest.raises(sqlite3.IntegrityError):
        git.add_pair(1, 3, "x", "y")
    with pytest.raises(sqlite3.IntegrityError):
        git.add_pair(4, 2, "z", "x")


def test_bases_upsert_and_delete(git: GitState) -> None:
    pid = git.add_pair(1, 2, "x", "x")
    assert git.get_bases(pid) == {}
    git.set_base(pid, "refs/heads/main", "a" * 40)
    git.set_base(pid, "refs/tags/v1", "b" * 40)
    git.set_base(pid, "refs/heads/main", "c" * 40)
    assert git.get_bases(pid) == {"refs/heads/main": "c" * 40, "refs/tags/v1": "b" * 40}
    git.delete_base(pid, "refs/tags/v1")
    assert git.get_bases(pid) == {"refs/heads/main": "c" * 40}


def test_conflict_refs(git: GitState) -> None:
    pid = git.add_pair(1, 2, "x", "x")
    ref = "refs/heads/airtap/conflict/lab/main"
    git.set_conflict_ref(pid, "a", ref, "refs/heads/main", "1" * 40)
    git.set_conflict_ref(pid, "a", ref, "refs/heads/main", "2" * 40)  # updated in place
    git.set_conflict_ref(
        pid, "b", "refs/heads/airtap/conflict/office/main", "refs/heads/main", "3" * 40
    )
    found = git.get_conflict_refs(pid)
    assert [(c.side, c.sha) for c in found] == [("a", "2" * 40), ("b", "3" * 40)]
    git.delete_conflict_ref(pid, "a", ref)
    assert [c.side for c in git.get_conflict_refs(pid)] == ["b"]


def test_removing_a_pair_removes_everything_about_it(git: GitState) -> None:
    pid = git.add_pair(1, 2, "x", "x")
    other = git.add_pair(3, 4, "y", "y")
    git.set_base(pid, "refs/heads/main", "a" * 40)
    git.set_conflict_ref(
        pid, "a", "refs/heads/airtap/conflict/lab/main", "refs/heads/main", "1" * 40
    )
    git.touch_cache(pid, 100)
    git.set_base(other, "refs/heads/main", "b" * 40)
    git.remove_pair(pid)
    assert git.get_pair(pid) is None
    assert git.get_bases(pid) == {} and git.get_conflict_refs(pid) == []
    assert git.total_cache_size() == 0
    assert git.get_bases(other) == {"refs/heads/main": "b" * 40}


def test_cache_entries_lru_order_and_pinning(git: GitState) -> None:
    p1, p2, p3 = (git.add_pair(i, i + 100, f"x{i}", f"x{i}") for i in (1, 2, 3))
    git.touch_cache(p1, 10)
    git.touch_cache(p2, 20)
    git.touch_cache(p3, 30)
    git.touch_cache(p1)  # used again, size unchanged
    assert [e.pair_id for e in git.list_cache_lru()] == [p2, p3, p1]
    assert {e.pair_id: e.size_bytes for e in git.list_cache_lru()} == {p1: 10, p2: 20, p3: 30}
    assert git.total_cache_size() == 60
    git.touch_cache(p2, 25)
    assert git.total_cache_size() == 65
    git.set_cache_pinned(p3, True)
    assert {e.pair_id: e.pinned for e in git.list_cache_lru()} == {p1: False, p2: False, p3: True}
    git.remove_cache_entry(p2)
    assert [e.pair_id for e in git.list_cache_lru()] == [p3, p1]
