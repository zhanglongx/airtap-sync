from pathlib import Path

import pytest

from airtap_sync import __version__
from airtap_sync.cli import main
from airtap_sync.core.config import load_config
from airtap_sync.core.events import ExitCode


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"airtap-sync {__version__}"


def test_version_comes_from_package_metadata() -> None:
    from importlib.metadata import version

    assert __version__ == version("airtap-sync")


def test_command_is_required(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main([])
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "argv",
    [["status"], ["cache", "list"], ["cache", "gc"], ["cache", "clear"]],
)
def test_read_only_and_cache_commands_do_not_create_a_state_database(
    argv: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "config.toml"
    assert main(["-c", str(config), "config", "init"]) == ExitCode.OK
    capsys.readouterr()
    assert main(["-c", str(config), *argv]) == ExitCode.OK
    assert "还没有运行过" in capsys.readouterr().out
    assert not (tmp_path / "state.db").exists()


def test_config_init_writes_a_loadable_template(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "conf" / "config.toml"
    assert main(["-c", str(path), "config", "init"]) == ExitCode.OK
    assert load_config(path).side_a.name == "office"
    assert main(["-c", str(path), "config", "init"]) == ExitCode.ERROR  # refuses to overwrite
    assert "--force" in capsys.readouterr().err
    path.write_text("changed", encoding="utf-8")
    assert main(["-c", str(path), "config", "init", "--force"]) == ExitCode.OK
    assert load_config(path).side_a.name == "office"


def test_config_check_reports_missing_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["-c", str(tmp_path / "nope.toml"), "config", "check"]) == ExitCode.ERROR
    assert "找不到配置文件" in capsys.readouterr().err


@pytest.fixture
def user_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    home = tmp_path / "home"
    monkeypatch.setenv("LOCALAPPDATA", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    return home / "airtap-sync"


def test_config_init_writes_to_the_current_directory_by_default(user_dir: Path) -> None:
    assert main(["config", "init"]) == ExitCode.OK
    assert (Path.cwd() / "config.toml").is_file()
    assert not user_dir.exists()


def test_config_init_user_writes_to_the_user_directory(user_dir: Path) -> None:
    assert main(["config", "init", "--user"]) == ExitCode.OK
    assert load_config(user_dir / "config.toml").side_a.name == "office"
    assert not (Path.cwd() / "config.toml").exists()


def test_config_init_user_and_explicit_path_exclude_each_other(
    user_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["-c", "x.toml", "config", "init", "--user"]) == ExitCode.ERROR
    assert "--user" in capsys.readouterr().err


def test_commands_find_the_config_in_the_user_directory(
    user_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["config", "init", "--user"]) == ExitCode.OK
    capsys.readouterr()
    assert main(["status"]) == ExitCode.OK
    assert "还没有运行过" in capsys.readouterr().out
    assert not (Path.cwd() / "state.db").exists()


def test_missing_config_lists_where_it_looked(
    user_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["status"]) == ExitCode.ERROR
    err = capsys.readouterr().err
    assert str(Path.cwd() / "config.toml") in err
    assert str(user_dir / "config.toml") in err
