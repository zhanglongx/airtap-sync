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
