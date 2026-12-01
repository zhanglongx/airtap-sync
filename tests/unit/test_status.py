from pathlib import Path

import pytest

from airtap_sync.core.config import Config, format_size, parse_config
from airtap_sync.core.events import Event, ExitCode, Outcome
from airtap_sync.core.state import StateDb
from airtap_sync.gitsync.state import GitState
from airtap_sync.gitsync.status import cache_list_lines, status_lines


@pytest.fixture
def config(tmp_path: Path) -> Config:
    raw = {
        "sides": {
            "a": {"name": "office", "url": "http://a.example", "token": "ta"},
            "b": {"name": "lab", "url": "http://b.example", "token": "tb"},
        },
        "cache": {"max_size": "1G"},
    }
    return parse_config(raw, tmp_path / "config.toml")


@pytest.fixture
def db(config: Config):
    with StateDb(config.state_db) as db:
        yield db


@pytest.mark.parametrize(
    ("size", "text"),
    [(0, "0 B"), (1023, "1023 B"), (1024, "1.0 KiB"), (1536, "1.5 KiB"), (5 * 1024**2, "5.0 MiB"),
     (3 * 1024**3, "3.0 GiB"), (250 * 1024**3, "250.0 GiB")],
)  # fmt: skip
def test_format_size(size: int, text: str) -> None:
    assert format_size(size) == text


def test_last_run_can_ignore_dry_runs(db: StateDb) -> None:
    real = db.start_run("sync", "0.1", dry_run=False)
    dry = db.start_run("sync", "0.1", dry_run=True)
    assert db.last_run()["id"] == dry  # type: ignore[index]
    assert db.last_run("sync", dry_run=False)["id"] == real  # type: ignore[index]
    assert db.last_run("sync", dry_run=True)["id"] == dry  # type: ignore[index]
    assert db.last_run("baseline", dry_run=False) is None


def test_status_of_an_empty_database(config: Config, db: StateDb) -> None:
    lines = status_lines(config, db)
    assert lines[0] == "office <-> lab：0 个工程对，暂停 0 个"
    assert "还没有执行过真正的同步" in lines[1]
    assert lines[-1] == "缓存：0 个仓库，共 0 B，上限 1.0 GiB"


def test_status_shows_the_last_real_run_conflicts_and_paused_projects(
    config: Config, db: StateDb
) -> None:
    git = GitState(db)
    p1 = git.add_pair(1, 11, "g/conflicted", "g/conflicted")
    p2 = git.add_pair(2, 12, "g/gone", "g/gone")
    git.set_pair_state(p2, "paused", "lab 端的工程已删除")
    git.set_conflict_ref(
        p1, "a", "refs/heads/airtap/conflict/lab/main", "refs/heads/main", "1" * 40
    )
    git.touch_cache(p1, 3 * 1024**2)

    run_id = db.start_run("sync", "0.1.0", dry_run=False)
    for event in (
        Event("lab", "g/ok refs/heads/main", "快进", Outcome.OK),
        Event("", "g/conflicted refs/heads/main", "冲突", Outcome.CONFLICT, "分叉"),
        Event("lab", "g/bad refs/heads/x", "创建", Outcome.ERROR, "push failed"),
        Event("", "g/old", "跳过（归档）", Outcome.SKIPPED, "archived"),
    ):
        db.record_event(run_id, event)
    db.finish_run(run_id, int(ExitCode.ERROR))
    dry = db.start_run("sync", "0.1.0", dry_run=True)  # a later dry run must not hide the real one
    db.finish_run(dry, 0)

    text = "\n".join(status_lines(config, db))
    assert "2 个工程对，暂停 1 个" in text
    assert "结果：有错误" in text and "conflict 1" in text and "error 1" in text
    assert "conflict: g/conflicted refs/heads/main 冲突 分叉" in text
    assert "error: [lab] g/bad refs/heads/x 创建 push failed" in text
    assert "archived" not in text  # skips are only in the report
    assert "未解决的冲突分支（1）" in text
    assert "g/conflicted refs/heads/main（office 端的 refs/heads/airtap/conflict/lab/main）" in text
    assert "暂停的工程（1）" in text and "g/gone：lab 端的工程已删除" in text
    assert "缓存：1 个仓库，共 3.0 MiB" in text


def test_status_marks_a_run_that_never_finished(config: Config, db: StateDb) -> None:
    db.start_run("sync", "0.1.0")
    assert "未正常结束" in "\n".join(status_lines(config, db))


def test_cache_list(config: Config, db: StateDb, tmp_path: Path) -> None:
    git = GitState(db)
    old = git.add_pair(1, 11, "g/old", "g/old")
    new = git.add_pair(2, 12, "g/new", "g/new")
    git.touch_cache(old, 2 * 1024**2)
    git.touch_cache(new, 5 * 1024**2)
    git.set_cache_pinned(old, True)
    (config.cache.dir / "77.git").mkdir(parents=True)
    lines = cache_list_lines(config, db)
    assert lines[0].startswith("缓存目录：")
    assert "g/new" in lines[1] and "5.0 MiB" in lines[1]  # most recently used first
    assert "g/old" in lines[2] and "[固定]" in lines[2]
    assert lines[3] == "合计 2 个仓库，7.0 MiB / 上限 1.0 GiB"
    assert "无主目录 1 个" in lines[4] and "77.git" in lines[4]
