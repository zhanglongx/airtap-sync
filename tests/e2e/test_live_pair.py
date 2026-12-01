"""Live end-to-end test of one project pair on the two test GitLab instances.

Needs ``config-test.toml`` (git-ignored) in the repository root, with a non-admin sync account
that may create top-level groups. Run with ``pytest -m slow``. Everything is created in a
throw-away group that is deleted at the end.
"""

import hashlib
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from airtap_sync.core.config import Config, ConfigError, load_config
from airtap_sync.core.events import Event, Outcome
from airtap_sync.core.proc import run
from airtap_sync.core.state import StateDb
from airtap_sync.gitsync.cache import CacheManager
from airtap_sync.gitsync.executor import PairSyncer
from airtap_sync.gitsync.git import ls_remote
from airtap_sync.gitsync.lfs import LfsClient
from airtap_sync.gitsync.side import GitLabSide, RemoteProject
from airtap_sync.gitsync.state import GitState
from tests.conftest import Work, git

pytestmark = pytest.mark.slow

CONFIG = Path(__file__).resolve().parents[2] / "config-test.toml"


@pytest.fixture(scope="module")
def config() -> Config:
    try:
        return load_config(CONFIG)
    except ConfigError as exc:
        pytest.skip(f"no usable config-test.toml: {exc}")


class Live:
    """Two GitLabs, one throw-away project on each, and a local work repository."""

    def __init__(self, config: Config, root: Path) -> None:
        self.sides = {
            "a": GitLabSide(config.side_a, config.network),
            "b": GitLabSide(config.side_b, config.network),
        }
        self.run_id = f"e2e-{int(time.time())}"
        self.groups = {}
        self.projects = {}
        for key, side in self.sides.items():
            group = side.client.create_group(self.run_id, self.run_id)
            project = side.client.create_project("pair", "pair", group.id, lfs_enabled=True)
            self.groups[key], self.projects[key] = group, project
        self.db = StateDb(root / "state.db")
        self.state = GitState(self.db)
        self.cache = CacheManager(root / "cache", self.state, 10**10)
        self.work = Work(root / "work")
        self.pair_id = self.state.add_pair(
            self.projects["a"].id,
            self.projects["b"].id,
            self.projects["a"].path_with_namespace,
            self.projects["b"].path_with_namespace,
        )
        self.lfs_data: dict[str, bytes] = {}

    def remote(self, key: str) -> RemoteProject:
        p = self.projects[key]
        return RemoteProject(p.id, p.path_with_namespace)

    def url(self, key: str) -> str:
        return self.sides[key].repo_url(self.projects[key].path_with_namespace)

    def refs(self, key: str) -> dict[str, str]:
        refs = ls_remote(self.url(key), self.sides[key].auth)
        return {r: s for r, s in refs.items() if "/airtap/" not in r}

    def conflict_refs(self, key: str) -> dict[str, str]:
        refs = ls_remote(self.url(key), self.sides[key].auth)
        return {r: s for r, s in refs.items() if "/airtap/conflict/" in r}

    def push(self, key: str, *refspecs: str) -> None:
        side = self.sides[key]
        run(
            ["git", "-C", self.work.path, "push", "--quiet", self.url(key), *refspecs],
            env=side.auth.env(),
        )

    def add_lfs_file(self, key: str, name: str, data: bytes, parent: str | None = None) -> str:
        """Commit a pointer file and make the data available on ``key`` (like a git-lfs push)."""
        oid = hashlib.sha256(data).hexdigest()
        text = f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(data)}\n"
        if parent is not None:
            git("checkout", "--quiet", "--detach", parent, cwd=self.work.path)
        sha = self.work.commit_file(name, text, f"lfs {name}")
        self.upload_lfs(key, data)
        return sha

    def upload_lfs(self, key: str, data: bytes) -> None:
        oid = hashlib.sha256(data).hexdigest()
        client = LfsClient(self.url(key), self.sides[key].config.token)
        tmp = self.work.path.parent / f"{oid}.tmp"
        tmp.write_bytes(data)
        try:
            client.upload(oid, len(data), tmp)
        finally:
            tmp.unlink()
        self.lfs_data[oid] = data

    def sync(self, first_ref: str | None = None) -> list[Event]:
        pair = self.state.get_pair(self.pair_id)
        assert pair is not None
        syncer = PairSyncer(self.state, self.cache, self.sides, dry_run=False)
        return syncer.sync(pair, self.remote("a"), self.remote("b"), first_ref=first_ref)

    def lfs_object_on(self, key: str, data: bytes, tmp: Path) -> bool:
        oid = hashlib.sha256(data).hexdigest()
        client = LfsClient(self.url(key), self.sides[key].config.token)
        client.download(oid, len(data), tmp)
        return tmp.read_bytes() == data

    def close(self) -> None:
        for key, side in self.sides.items():
            try:
                side.client._request("DELETE", f"groups/{self.groups[key].id}")
            finally:
                side.close()
        self.db.close()


@pytest.fixture(scope="module")
def live(config: Config, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Live]:
    root = tmp_path_factory.mktemp("live")
    world = Live(config, root)
    try:
        yield world
    finally:
        world.close()


def problems(events: list[Event]) -> list[Event]:
    return [e for e in events if e.outcome in (Outcome.ERROR, Outcome.CONFLICT, Outcome.ATTENTION)]


def test_initial_copy_with_lfs_tags_and_unicode_names(live: Live, tmp_path: Path) -> None:
    d1 = b"first large object " * 500
    c1 = live.add_lfs_file("a", "data/one.bin", d1)
    live.work.commit("second")
    live.work.tag("v1", annotated=True)
    live.push(
        "a", "main:refs/heads/master", "main:refs/heads/dev", "main:refs/heads/特性/测试", "v1"
    )

    events = live.sync(first_ref="refs/heads/master")
    assert problems(events) == [], events
    assert live.refs("a") == live.refs("b") and len(live.refs("a")) == 4
    assert live.lfs_object_on("b", d1, tmp_path / "d1")
    # the default branch of the new project is the source's default (pushed first)
    default = live.sides["b"].client.get_project(live.projects["b"].id).default_branch
    assert default == "master"
    assert c1 and live.sync() == []  # nothing left to do: quick skip


def test_incremental_changes_in_both_directions_and_deletion(live: Live, tmp_path: Path) -> None:
    head = live.refs("a")["refs/heads/master"]
    d2 = b"second object " * 400
    c2 = live.add_lfs_file("a", "data/two.bin", d2, parent=head)
    live.push("a", f"{c2}:refs/heads/master")
    events = live.sync()
    assert problems(events) == [], events
    assert live.refs("b")["refs/heads/master"] == c2
    assert live.lfs_object_on("b", d2, tmp_path / "d2")

    d3 = b"made on side b " * 300
    c3 = live.add_lfs_file("b", "data/three.bin", d3, parent=c2)
    live.push("b", f"{c3}:refs/heads/master")
    assert problems(live.sync()) == []
    assert live.refs("a")["refs/heads/master"] == c3
    assert live.lfs_object_on("a", d3, tmp_path / "d3")

    live.push("a", ":refs/heads/dev")
    events = live.sync()
    assert [e.action for e in events] == ["删除"] and problems(events) == []
    assert "refs/heads/dev" not in live.refs("b")


def test_conflict_and_its_resolution(live: Live) -> None:
    base = live.refs("a")["refs/heads/master"]
    on_a = live.work.commit("on a", parent=base)
    on_b = live.work.commit("on b", parent=base)
    live.push("a", f"{on_a}:refs/heads/feature")
    live.push("b", f"{on_b}:refs/heads/feature")
    # a feature branch that exists on both sides with different histories: no base, diverged
    events = live.sync()
    assert [e.outcome for e in events if e.action == "冲突"] == [Outcome.CONFLICT]
    name_a, name_b = live.sides["a"].name, live.sides["b"].name
    assert live.conflict_refs("a") == {f"refs/heads/airtap/conflict/{name_b}/feature": on_b}
    assert live.conflict_refs("b") == {f"refs/heads/airtap/conflict/{name_a}/feature": on_a}
    assert (
        live.refs("a")["refs/heads/feature"] == on_a
        and live.refs("b")["refs/heads/feature"] == on_b
    )

    # a human merges b's version into a's branch on side a
    git("checkout", "--quiet", "--detach", on_a, cwd=live.work.path)
    git("merge", "--no-edit", "--no-ff", on_b, cwd=live.work.path)
    merged = git("rev-parse", "HEAD", cwd=live.work.path)
    live.push("a", f"{merged}:refs/heads/feature")
    events = live.sync()
    assert problems(events) == [], events
    assert live.refs("b")["refs/heads/feature"] == merged
    assert live.conflict_refs("a") == {} and live.conflict_refs("b") == {}
    assert live.sync() == []
