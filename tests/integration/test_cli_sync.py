"""``airtap-sync sync`` and ``baseline`` end to end, with in-memory GitLabs behind the CLI."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from airtap_sync import cli
from airtap_sync.core.events import ExitCode
from airtap_sync.core.lock import InstanceLock
from airtap_sync.gitsync.cache import remove_tree
from tests.integration.engine_world import EngineWorld, commit_and_seed

CONFIG = """
data_dir = "data"

[sides.a]
name = "office"
url = "http://a.example"
token = "ta"

[sides.b]
name = "lab"
url = "http://b.example"
token = "tb"
"""


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[EngineWorld, Path]]:
    world_root = tmp_path / "world"
    world_root.mkdir()
    world = EngineWorld(world_root)
    cli_dir = tmp_path / "cli"
    cli_dir.mkdir()
    config = cli_dir / "config.toml"
    config.write_text(CONFIG, encoding="utf-8")
    monkeypatch.setattr(cli, "_open_sides", lambda cfg: world.sides)
    yield world, config
    world.close()


def run(config: Path, *args: str) -> int:
    return cli.main(["-c", str(config), *args])


def reports(config: Path) -> list[Path]:
    return sorted((config.parent / "data" / "reports").glob("report-*.md"))


def test_sync_creates_reports_and_a_second_run_is_quiet(env, capsys) -> None:
    world, config = env
    world.ga.add_group("g", role=50)
    src = world.ga.add_project("g/p")
    commit_and_seed(world, src, "main")
    assert run(config, "sync") == ExitCode.OK
    out = capsys.readouterr().out
    assert "完成" in out and "报告：" in out
    assert world.gb.project_at("g/p") is not None
    assert len(reports(config)) == 1
    assert (config.parent / "data" / "state.db").exists()

    assert run(config, "sync") == ExitCode.OK
    assert "事件：无" in capsys.readouterr().out


def test_a_conflict_gives_exit_code_1_and_names_the_branch(env, capsys) -> None:
    world, config = env
    for g in (world.ga, world.gb):
        g.add_group("g", role=50)
    pa, pb = world.ga.add_project("g/p"), world.gb.add_project("g/p")
    base = commit_and_seed(world, pa, "main")
    world.push(pb, f"{base}:refs/heads/main")
    assert run(config, "sync") == ExitCode.OK
    a2 = world.work.commit("a2", parent=base)
    b2 = world.work.commit("b2", parent=base)
    world.push(pa, f"{a2}:refs/heads/main")
    world.push(pb, f"{b2}:refs/heads/main")
    assert run(config, "sync") == ExitCode.ATTENTION
    out = capsys.readouterr().out
    assert "conflict:" in out and "g/p refs/heads/main" in out


def test_an_error_gives_exit_code_2(env, capsys) -> None:
    world, config = env
    for g in (world.ga, world.gb):
        g.add_group("g", role=50)
    pa, pb = world.ga.add_project("g/p"), world.gb.add_project("g/p")
    c1 = commit_and_seed(world, pa, "main")
    world.push(pb, f"{c1}:refs/heads/main")
    run(config, "sync")
    remove_tree(pb.bare)
    assert run(config, "sync") == ExitCode.ERROR
    assert "error:" in capsys.readouterr().out


def test_dry_run_changes_nothing_but_still_reports(env, capsys) -> None:
    world, config = env
    world.ga.add_group("g", role=50)
    commit_and_seed(world, world.ga.add_project("g/p"), "main")
    assert run(config, "sync", "--dry-run") == ExitCode.OK
    assert world.gb.creations() == []
    (report,) = reports(config)
    assert "dry-run" in report.read_text(encoding="utf-8")


def test_open_report_option_opens_the_html_report(env, monkeypatch) -> None:
    world, config = env
    opened: list[Path] = []
    monkeypatch.setattr(cli, "_open_report", opened.append)
    assert run(config, "sync") == ExitCode.OK
    assert opened == []
    assert run(config, "sync", "--open-report") == ExitCode.OK
    (path,) = opened
    assert path.suffix == ".html" and path.exists()


def test_project_option_limits_the_run(env) -> None:
    world, config = env
    world.ga.add_group("g", role=50)
    for name in ("one", "two"):
        commit_and_seed(world, world.ga.add_project(f"g/{name}"), "main")
    assert run(config, "sync", "--project", "g/one") == ExitCode.OK
    assert world.gb.project_at("g/one") is not None and world.gb.project_at("g/two") is None


def test_baseline_command(env, capsys) -> None:
    world, config = env
    for g in (world.ga, world.gb):
        g.add_group("g", role=50)
    pa, pb = world.ga.add_project("g/p"), world.gb.add_project("g/p")
    c1 = commit_and_seed(world, pa, "main")
    world.push(pb, f"{c1}:refs/heads/main")
    assert run(config, "baseline") == ExitCode.OK
    assert "完成" in capsys.readouterr().out
    assert world.gb.creations() == []
    assert run(config, "sync") == ExitCode.OK


def test_a_running_instance_blocks_another(env, capsys) -> None:
    world, config = env
    run(config, "sync")  # creates the data directory
    with InstanceLock(config.parent / "data" / "airtap-sync.lock"):
        assert run(config, "sync") == ExitCode.ERROR
    assert "另一个 airtap-sync 实例" in capsys.readouterr().err


def test_missing_config_is_reported(tmp_path: Path, capsys) -> None:
    assert cli.main(["-c", str(tmp_path / "nope.toml"), "sync"]) == ExitCode.ERROR
    assert "找不到配置文件" in capsys.readouterr().err
