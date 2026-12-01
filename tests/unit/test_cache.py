import os
import stat
from pathlib import Path

import pytest

from airtap_sync.core.state import StateDb
from airtap_sync.gitsync.cache import CacheManager, remove_tree
from airtap_sync.gitsync.state import GitState


@pytest.fixture
def state(tmp_path: Path):
    with StateDb(tmp_path / "state.db") as db:
        yield GitState(db)


def make_cache(tmp_path: Path, state: GitState, max_size: int) -> CacheManager:
    return CacheManager(tmp_path / "cache", state, max_size)


def add_pair(state: GitState, n: int) -> int:
    return state.add_pair(n, n + 100, f"g/p{n}", f"g/p{n}")


def fake_repo(cache: CacheManager, pair_id: int, size: int) -> None:
    """A 'repository' directory of a given size, registered as used just now."""
    path = cache.repo_path(pair_id)
    path.mkdir(parents=True)
    (path / "HEAD").write_text("ref: refs/heads/main\n")
    (path / "blob").write_bytes(b"x" * size)
    cache.state.touch_cache(pair_id, size + len("ref: refs/heads/main\n"))


def test_open_creates_the_repository_with_both_remotes(tmp_path: Path, state: GitState) -> None:
    cache = make_cache(tmp_path, state, 10**9)
    pid = add_pair(state, 1)
    repo = cache.open(pid, {"a": "file:///a.git", "b": "file:///b.git"})
    assert repo.exists() and repo.path == tmp_path / "cache" / f"{pid}.git"
    assert [e.pair_id for e in state.list_cache_lru()] == [pid]
    again = cache.open(pid, {"a": "file:///moved.git", "b": "file:///b.git"})
    assert again.path == repo.path


def test_open_replaces_a_half_created_directory(tmp_path: Path, state: GitState) -> None:
    cache = make_cache(tmp_path, state, 10**9)
    pid = add_pair(state, 1)
    cache.repo_path(pid).mkdir(parents=True)
    (cache.repo_path(pid) / "junk").write_text("interrupted")
    repo = cache.open(pid, {"a": "file:///a.git"})
    assert repo.exists() and not (repo.path / "junk").exists()


def test_finish_records_the_real_size(tmp_path: Path, state: GitState) -> None:
    cache = make_cache(tmp_path, state, 10**9)
    pid = add_pair(state, 1)
    repo = cache.open(pid, {"a": "file:///a.git"})
    report = cache.finish(pid)
    assert report.size == repo.size_bytes() > 0
    assert state.total_cache_size() == report.size
    assert not report.over_limit and report.evicted == ()


def test_least_recently_used_repositories_are_evicted_first(
    tmp_path: Path, state: GitState
) -> None:
    cache = make_cache(tmp_path, state, 250)
    p1, p2, p3 = (add_pair(state, n) for n in (1, 2, 3))
    for pid in (p1, p2, p3):
        fake_repo(cache, pid, 100)  # touched in this order: p1 is the oldest
    evicted = cache.evict()
    assert evicted == [p1, p2][: len(evicted)] and p1 in evicted
    assert not cache.repo_path(p1).exists() and cache.repo_path(p3).exists()
    assert state.total_cache_size() <= 250


def test_the_repository_in_use_and_pinned_ones_are_never_evicted(
    tmp_path: Path, state: GitState
) -> None:
    cache = make_cache(tmp_path, state, 100)
    p1, p2, p3 = (add_pair(state, n) for n in (1, 2, 3))
    for pid in (p1, p2, p3):
        fake_repo(cache, pid, 100)
    state.set_cache_pinned(p1, True)
    evicted = cache.evict(keep={p3})
    assert evicted == [p2]
    assert cache.repo_path(p1).exists() and cache.repo_path(p3).exists()


def test_a_single_project_larger_than_the_cache_is_allowed_but_flagged(
    tmp_path: Path, state: GitState
) -> None:
    cache = make_cache(tmp_path, state, 10)
    pid = add_pair(state, 1)
    cache.open(pid, {"a": "file:///a.git"})
    report = cache.finish(pid)
    assert report.over_limit and report.evicted == () and cache.repo_path(pid).exists()


def test_finish_evicts_others_but_not_itself(tmp_path: Path, state: GitState) -> None:
    cache = make_cache(tmp_path, state, 1)
    old, current = add_pair(state, 1), add_pair(state, 2)
    fake_repo(cache, old, 50)
    cache.open(current, {"a": "file:///a.git"})
    report = cache.finish(current)
    assert report.evicted == (old,) and cache.repo_path(current).exists()
    assert not cache.repo_path(old).exists()


def test_clear_orphans_and_tmp(tmp_path: Path, state: GitState) -> None:
    cache = make_cache(tmp_path, state, 10**9)
    p1, p2 = add_pair(state, 1), add_pair(state, 2)
    fake_repo(cache, p1, 10)
    fake_repo(cache, p2, 10)
    state.set_cache_pinned(p2, True)
    (tmp_path / "cache" / "99.git").mkdir()
    (tmp_path / "cache" / "stray.git").mkdir()
    cache.tmp_dir().mkdir()
    (cache.tmp_dir() / "abc.part").write_bytes(b"partial")
    assert [p.name for p in cache.orphans()] == ["99.git", "stray.git"]
    assert cache.clear() == [p1] and cache.repo_path(p2).exists()
    assert not cache.tmp_dir().exists()
    assert cache.clear(include_pinned=True) == [p2]
    assert state.list_cache_lru() == []


def test_remove_tree_handles_read_only_files(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "objects").mkdir(parents=True)
    f = root / "objects" / "pack.idx"
    f.write_text("x")
    f.chmod(stat.S_IREAD)
    root.joinpath("objects").chmod(stat.S_IREAD | stat.S_IEXEC | stat.S_IWRITE)
    remove_tree(root)
    assert not root.exists()
    remove_tree(root)  # a missing directory is fine
    assert os.path.exists(tmp_path)
