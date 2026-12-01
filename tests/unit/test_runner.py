import os
import time
from datetime import datetime
from pathlib import Path

import pytest

from airtap_sync.core.config import Config, parse_config
from airtap_sync.core.events import Event, ExitCode, Outcome
from airtap_sync.core.lock import InstanceLock
from airtap_sync.core.report import prune_reports
from airtap_sync.core.runner import RunnerError, run_command, summarize
from airtap_sync.core.state import StateDb


def make_config(tmp_path: Path, **retention: int) -> Config:
    raw = {
        "sides": {
            "a": {"name": "office", "url": "http://a.example", "token": "ta"},
            "b": {"name": "lab", "url": "http://b.example", "token": "tb"},
        },
        "retention": retention,
    }
    return parse_config(raw, tmp_path / "config.toml")


def ok_events(db: StateDb) -> list[Event]:
    return [Event("lab", "g/p refs/heads/main", "快进", Outcome.OK, "a..b")]


def test_a_run_is_recorded_reported_and_mapped_to_an_exit_code(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    events = [
        Event("lab", "g/p refs/heads/main", "快进", Outcome.OK),
        Event("", "g/q refs/heads/x", "冲突", Outcome.CONFLICT, "diverged"),
    ]
    result = run_command(config, "sync", lambda db: events, title="同步报告")
    assert result.exit_code == ExitCode.ATTENTION and result.events == events
    assert result.report_md is not None and result.report_md.exists()
    assert result.report_html is not None and "同步报告" in result.report_html.read_text(
        encoding="utf-8"
    )
    with StateDb(config.state_db) as db:
        last = db.last_run("sync")
        assert last is not None and last["exit_code"] == 1 and last["finished_at"]
        assert db.run_events(last["id"]) == events
        assert db.get_meta("side_a") == "office"
    assert list(config.state_backup_dir.glob("state-*.db"))  # backed up before the run


def test_an_exception_becomes_an_error_event_not_a_crash(tmp_path: Path) -> None:
    def boom(db: StateDb) -> list[Event]:
        raise RuntimeError("kaboom")

    result = run_command(make_config(tmp_path), "sync", boom, title="t")
    assert result.exit_code == ExitCode.ERROR
    assert result.events[0].outcome is Outcome.ERROR and "kaboom" in result.events[0].detail


def test_dry_run_is_marked_and_does_not_back_up(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    result = run_command(config, "sync", ok_events, title="t", dry_run=True)
    assert not config.state_backup_dir.exists()
    assert result.report_md is not None and "dry-run" in result.report_md.read_text(
        encoding="utf-8"
    )
    with StateDb(config.state_db) as db:
        last = db.last_run()
        assert last is not None and last["dry_run"] == 1


def test_a_second_instance_is_refused_and_the_lock_is_released_afterwards(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with InstanceLock(config.lock_path):
        with pytest.raises(RunnerError, match="另一个 airtap-sync 实例"):
            run_command(config, "sync", ok_events, title="t")
    run_command(config, "sync", ok_events, title="t")  # free again
    run_command(config, "sync", ok_events, title="t")  # ... also after a normal finish


def test_the_lock_is_released_when_the_state_cannot_be_used(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    run_command(config, "sync", ok_events, title="t")
    other = parse_config(
        {
            "sides": {
                "a": {"name": "other", "url": "http://a.example", "token": "ta"},
                "b": {"name": "lab", "url": "http://b.example", "token": "tb"},
            }
        },
        tmp_path / "config.toml",
    )
    with pytest.raises(RunnerError, match="名字确定后不能修改"):
        run_command(other, "sync", ok_events, title="t")
    with InstanceLock(config.lock_path):  # not left locked
        pass


def test_old_reports_are_pruned_and_new_ones_kept(tmp_path: Path) -> None:
    reports = tmp_path / "reports"
    reports.mkdir()
    old = reports / "report-20200101-000000.md"
    old_html = reports / "report-20200101-000000.html"
    fresh = reports / "report-20990101-000000.md"
    other = reports / "notes.txt"
    for f in (old, old_html, fresh, other):
        f.write_text("x")
    long_ago = time.time() - 100 * 86400
    for f in (old, old_html, other):
        os.utime(f, (long_ago, long_ago))
    assert prune_reports(reports, 30) == 2
    assert not old.exists() and not old_html.exists() and fresh.exists() and other.exists()
    assert prune_reports(tmp_path / "missing", 30) == 0


def test_summary_lists_everything_that_needs_a_human(tmp_path: Path) -> None:
    result = run_command(
        make_config(tmp_path),
        "sync",
        lambda db: [
            Event("lab", "g/p", "快进", Outcome.OK),
            Event("lab", "g/q", "创建", Outcome.ERROR, "push failed"),
            Event("", "g/r", "冲突", Outcome.CONFLICT, "diverged"),
            Event("", "g/s", "跳过（归档）", Outcome.SKIPPED, "archived"),
        ],
        title="t",
    )
    lines = summarize(result)
    assert lines[0].startswith("完成") and "error 1" in lines[0] and "ok 1" in lines[0]
    assert any("error: [lab] g/q 创建 push failed" in line for line in lines)
    assert any("conflict:" in line for line in lines)
    assert not any("archived" in line for line in lines)  # skips are only in the report
    assert lines[-1].startswith("报告：")
    assert datetime.now() >= result.started_at
