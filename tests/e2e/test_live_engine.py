"""Live end-to-end test of the project level: a new nested project appears on the other side.

Needs ``config-test.toml`` (see test_live_pair.py); run with ``pytest -m slow``.
"""

import hashlib
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from airtap_sync.core.config import Config, ConfigError, load_config
from airtap_sync.core.events import Outcome
from airtap_sync.core.proc import run
from airtap_sync.core.state import StateDb
from airtap_sync.gitsync.cache import CacheManager
from airtap_sync.gitsync.engine import SyncEngine
from airtap_sync.gitsync.git import ls_remote
from airtap_sync.gitsync.lfs import LfsClient
from airtap_sync.gitsync.side import GitLabSide
from airtap_sync.gitsync.state import GitState
from tests.conftest import Work

pytestmark = pytest.mark.slow

CONFIG = Path(__file__).resolve().parents[2] / "config-test.toml"


@pytest.fixture(scope="module")
def config() -> Config:
    try:
        return load_config(CONFIG)
    except ConfigError as exc:
        pytest.skip(f"no usable config-test.toml: {exc}")


@pytest.fixture
def sides(config: Config) -> Iterator[dict[str, GitLabSide]]:
    made = {
        "a": GitLabSide(config.side_a, config.network),
        "b": GitLabSide(config.side_b, config.network),
    }
    yield made
    for side in made.values():
        side.close()


def test_new_nested_project_is_created_on_the_other_side(
    config: Config, sides: dict[str, GitLabSide], tmp_path: Path
) -> None:
    a, b = sides["a"], sides["b"]
    top = f"e2e-{int(time.time())}"
    created_groups = []
    try:
        group = a.client.create_group(top, top, description="top level")
        created_groups.append((a, group.id))
        sub = a.client.create_group("sub", "sub", parent_id=group.id, description="nested")
        project = a.client.create_project(
            "app", "app", sub.id, description="the app", visibility="private", lfs_enabled=True
        )

        # content: a pointer file with its data uploaded to A, an annotated tag, a unicode branch
        work = Work(tmp_path / "work")
        data = b"engine e2e payload " * 200
        oid = hashlib.sha256(data).hexdigest()
        pointer = (
            f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(data)}\n"
        )
        work.commit_file("data.bin", pointer)
        work.tag("v1", annotated=True)
        url_a = a.repo_url(project.path_with_namespace)
        blob = tmp_path / "blob"
        blob.write_bytes(data)
        LfsClient(url_a, a.config.token).upload(oid, len(data), blob)
        run(
            ["git", "-C", work.path, "push", "--quiet", url_a,
             "main:refs/heads/master", "main:refs/heads/特性/测试", "v1"],
            env=a.auth.env(),
        )  # fmt: skip

        with StateDb(tmp_path / "state.db") as db:
            state = GitState(db)
            cache = CacheManager(tmp_path / "cache", state, 10**10)
            engine = SyncEngine(config, state, cache, sides)
            events = engine.run((f"{top}/*",))
            bad = [
                e
                for e in events
                if e.outcome in (Outcome.ERROR, Outcome.CONFLICT, Outcome.ATTENTION)
            ]
            assert bad == [], events
            assert ("创建工程", Outcome.OK) in [(e.action, e.outcome) for e in events]

            created = b.client.get_project(f"{top}/sub/app")
            assert created is not None
            created_groups.append((b, b.client.get_group(top).id))  # type: ignore[union-attr]
            assert (created.description, created.visibility, created.lfs_enabled) == (
                "the app", "private", True,
            )  # fmt: skip
            assert created.default_branch == "master"
            nested = b.client.get_group(f"{top}/sub")
            assert nested is not None and nested.description == "nested"
            refs_a = ls_remote(url_a, a.auth)
            refs_b = ls_remote(b.repo_url(created.path_with_namespace), b.auth)
            assert refs_a == refs_b and len(refs_a) == 3
            downloaded = tmp_path / "check"
            LfsClient(b.repo_url(created.path_with_namespace), b.config.token).download(
                oid, len(data), downloaded
            )
            assert downloaded.read_bytes() == data

            assert engine.run((f"{top}/*",)) == []  # nothing left to do
    finally:
        for side, group_id in created_groups:
            side.client._request("DELETE", f"groups/{group_id}")
