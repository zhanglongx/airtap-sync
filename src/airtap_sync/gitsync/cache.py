"""Cache of bare repositories (one per project pair) with LRU eviction.

Only git history is cached; LFS objects are streamed through temporary files and never kept.
Evicted repositories are simply fetched again the next time the project changes.
"""

import logging
import os
import shutil
import stat
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from airtap_sync.gitsync.git import Repo
from airtap_sync.gitsync.state import GitState

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CacheReport:
    size: int  # size of the repository just processed
    evicted: tuple[int, ...]  # pair ids removed to get under the limit
    total: int  # cache size after eviction
    over_limit: bool  # still above the limit (a single project is larger than the whole cache)


def _make_writable_and_retry(func, path, exc_info) -> None:  # noqa: ANN001
    """rmtree error handler: git marks object files read-only, which Windows refuses to delete."""
    os.chmod(path, stat.S_IWRITE)
    func(path)


def remove_tree(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, onexc=lambda func, p, exc: _make_writable_and_retry(func, p, exc))


class CacheManager:
    def __init__(self, root: Path, state: GitState, max_size: int) -> None:
        self.root = root
        self.state = state
        self.max_size = max_size

    def repo_path(self, pair_id: int) -> Path:
        return self.root / f"{pair_id}.git"

    def tmp_dir(self) -> Path:
        return self.root / "tmp"

    def open(self, pair_id: int, urls: Mapping[str, str]) -> Repo:
        """The cache repository of a pair, created on first use; remotes follow ``urls``."""
        repo = Repo(self.repo_path(pair_id))
        if not repo.exists():
            remove_tree(repo.path)  # a half-created directory from an interrupted run
            repo = Repo.init_bare(repo.path)
        for key, url in urls.items():
            repo.ensure_remote(key, url)
        self.state.touch_cache(pair_id)
        return repo

    def finish(self, pair_id: int) -> CacheReport:
        """Record size and use of a repository that was just processed, then enforce the limit."""
        repo = Repo(self.repo_path(pair_id))
        size = repo.size_bytes() if repo.exists() else 0
        self.state.touch_cache(pair_id, size)
        evicted = self.evict(keep={pair_id})
        total = self.state.total_cache_size()
        return CacheReport(size, tuple(evicted), total, total > self.max_size)

    def evict(self, keep: Collection[int] = ()) -> list[int]:
        """Delete least recently used repositories until the cache fits; returns their pair ids."""
        evicted: list[int] = []
        for entry in self.state.list_cache_lru():
            if self.state.total_cache_size() <= self.max_size:
                break
            if entry.pinned or entry.pair_id in keep:
                continue
            log.info(
                "缓存超出上限，淘汰工程对 %d 的仓库（%d 字节）", entry.pair_id, entry.size_bytes
            )
            self.remove(entry.pair_id)
            evicted.append(entry.pair_id)
        return evicted

    def remove(self, pair_id: int) -> None:
        remove_tree(self.repo_path(pair_id))
        self.state.remove_cache_entry(pair_id)

    def clear(self, *, include_pinned: bool = False) -> list[int]:
        """Remove every cached repository (pinned ones too only if asked); returns the pair ids."""
        removed = []
        for entry in self.state.list_cache_lru():
            if entry.pinned and not include_pinned:
                continue
            self.remove(entry.pair_id)
            removed.append(entry.pair_id)
        self.clean_tmp()
        return removed

    def orphans(self) -> list[Path]:
        """Repository directories no pair knows about (left over after a pair was removed)."""
        known = {p.id for p in self.state.list_pairs()}
        found = []
        for path in sorted(self.root.glob("*.git")) if self.root.exists() else []:
            stem = path.name.removesuffix(".git")
            if not stem.isdigit() or int(stem) not in known:
                found.append(path)
        return found

    def clean_tmp(self) -> None:
        """Drop partial LFS downloads left behind by an interrupted run."""
        remove_tree(self.tmp_dir())
