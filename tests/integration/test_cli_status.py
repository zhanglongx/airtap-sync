"""``status`` and ``cache`` commands after real (fake-backed) runs."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from airtap_sync import cli
from airtap_sync.core.events import ExitCode
from airtap_sync.core.lock import InstanceLock
from tests.integration.engine_world import EngineWorld, commit_and_seed
from tests.integration.test_cli_sync import CONFIG


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[EngineWorld, Path]]:
    (tmp_path / "world").mkdir()
    world = EngineWorld(tmp_path / "world")
    (tmp_path / "cli").mkdir()
    config = tmp_path / "cli" / "config.toml"
    config.write_text(CONFIG, encoding="utf-8")
    monkeypatch.setattr(cli, "_open_sides", lambda cfg: world.sides)
    yield world, config
    world.close()


def run(config: Path, *args: str) -> int:
    return cli.main(["-c", str(config), *args])


def make_conflict(world: EngineWorld, config: Path) -> None:
    for g in (world.ga, world.gb):
        g.add_group("g", role=50)
    pa, pb = world.ga.add_project("g/p"), world.gb.add_project("g/p")
    base = commit_and_seed(world, pa, "main")
    world.push(pb, f"{base}:refs/heads/main")
    assert run(config, "sync") == ExitCode.OK
    a2, b2 = world.work.commit("a2", parent=base), world.work.commit("b2", parent=base)
    world.push(pa, f"{a2}:refs/heads/main")
    world.push(pb, f"{b2}:refs/heads/main")
    assert run(config, "sync") == ExitCode.ATTENTION


def test_status_lists_conflicts_and_the_cache(env, capsys) -> None:
    world, config = env
    make_conflict(world, config)
    capsys.readouterr()
    assert run(config, "status") == ExitCode.OK
    out = capsys.readouterr().out
    assert "office <-> lab：1 个工程对" in out
    assert "结果：有冲突或需人工处理的事项" in out
    assert "未解决的冲突分支（2）" in out and "g/p refs/heads/main" in out
    assert "缓存：1 个仓库" in out


def test_status_shows_paused_projects(env, capsys) -> None:
    world, config = env
    make_conflict(world, config)
    del world.gb.projects[world.gb.project_at("g/p").id]
    run(config, "sync")
    capsys.readouterr()
    run(config, "status")
    out = capsys.readouterr().out
    assert "暂停 1 个" in out and "暂停的工程（1）" in out and "g/p：" in out


def test_cache_list_gc_and_clear(env, capsys) -> None:
    world, config = env
    make_conflict(world, config)
    data = config.parent / "data"
    capsys.readouterr()
    assert run(config, "cache", "list") == ExitCode.OK
    out = capsys.readouterr().out
    assert "g/p" in out and "合计 1 个仓库" in out

    (data / "cache" / "999.git").mkdir()
    assert run(config, "cache", "gc") == ExitCode.OK
    assert "清理 1 个无主目录" in capsys.readouterr().out
    assert not (data / "cache" / "999.git").exists() and (data / "cache" / "1.git").exists()

    assert run(config, "cache", "clear") == ExitCode.OK
    assert "删除 1 个仓库" in capsys.readouterr().out
    assert not (data / "cache" / "1.git").exists()
    assert run(config, "sync") == ExitCode.ATTENTION  # still works: the cache is rebuilt on demand


def test_cache_changes_are_refused_while_a_sync_is_running(env, capsys) -> None:
    world, config = env
    make_conflict(world, config)
    capsys.readouterr()
    with InstanceLock(config.parent / "data" / "airtap-sync.lock"):
        assert run(config, "cache", "clear") == ExitCode.ERROR
        assert run(config, "cache", "gc") == ExitCode.ERROR
        assert run(config, "cache", "list") == ExitCode.OK  # listing is harmless
    assert "另一个 airtap-sync 实例" in capsys.readouterr().err
