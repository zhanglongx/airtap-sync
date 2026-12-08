from pathlib import Path

import pytest

from airtap_sync.core.config import (
    ConfigError,
    ProjectsConfig,
    find_config,
    load_config,
    parse_config,
    parse_size,
    render_template,
    user_config_path,
)

MINIMAL = """
[sides.a]
name = "office"
url = "http://gitlab-a.example/"
token = "tok-a"

[sides.b]
name = "lab"
url = "https://gitlab-b.example:8443"
token = "tok-b"
"""


def write(tmp_path: Path, text: str, name: str = "config.toml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_minimal_config_gets_defaults(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, MINIMAL))
    assert config.side_a.url == "http://gitlab-a.example"  # trailing slash stripped
    assert config.side_a.api_url == "http://gitlab-a.example/api/v4"
    assert config.side_b.repo_url("g/p") == "https://gitlab-b.example:8443/g/p.git"
    assert config.side("a") is config.side_a and config.side("b") is config.side_b
    assert config.side_a.proxy is None
    assert config.projects == ProjectsConfig(("*",), ())
    assert config.cache.max_size == 100 * 1024**3
    assert config.sync.observe_concurrency == 8
    assert config.network.api_retries == 3
    assert config.retention.state_backups == 7


def test_paths_are_relative_to_the_config_file(tmp_path: Path) -> None:
    sub = tmp_path / "conf"
    sub.mkdir()
    config = load_config(write(sub, MINIMAL + '\n[cache]\ndir = "c"\n'))
    assert config.data_dir == sub.resolve()
    assert config.cache.dir == sub.resolve() / "c"
    assert config.state_db == sub.resolve() / "state.db"
    assert config.reports_dir.parent == config.logs_dir.parent == sub.resolve()


def test_data_dir_moves_everything(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, 'data_dir = "data"\n' + MINIMAL))
    assert config.state_db == tmp_path.resolve() / "data" / "state.db"
    assert config.cache.dir == tmp_path.resolve() / "data" / "cache"


def test_utf8_bom_is_accepted(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_bytes(b"\xef\xbb\xbf" + MINIMAL.encode("utf-8"))
    assert load_config(path).side_a.name == "office"


def test_token_is_not_in_repr(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, MINIMAL))
    assert "tok-a" not in repr(config)


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="找不到配置文件"):
        load_config(tmp_path / "nope.toml")


def test_malformed_toml(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="格式错误"):
        load_config(write(tmp_path, "[sides.a\n"))


def test_not_utf8(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_bytes('name = "中文"'.encode("gbk"))
    with pytest.raises(ConfigError, match="UTF-8"):
        load_config(path)


@pytest.mark.parametrize(
    ("replacement", "message"),
    [
        (("[sides.b]", "[sides.c]"), "未知的配置项 c"),
        (('token = "tok-b"', ""), "sides.b：缺少必填项 token"),
        (('url = "https://gitlab-b.example:8443"', 'url = "ftp://x"'), "sides.b.url"),
        (('url = "https://gitlab-b.example:8443"', 'url = "http://u:p@x"'), "不能包含用户名"),
        (('name = "lab"', 'name = "office"'), "不能相同"),
        (('name = "lab"', 'name = "a/b"'), "sides.b.name"),
        (('name = "lab"', 'name = ".hidden"'), "sides.b.name"),
        (('token = "tok-b"', 'token = ""'), "sides.b.token"),
        (('token = "tok-b"', "token = 5"), "sides.b.token"),
        (('token = "tok-b"', 'token = "t"\nproxy = "nonsense"'), "sides.b.proxy"),
        (('token = "tok-b"', 'token = "t"\ntoken_x = 1'), "未知的配置项 token_x"),
    ],
)
def test_invalid_sides(tmp_path: Path, replacement: tuple[str, str], message: str) -> None:
    old, new = replacement
    with pytest.raises(ConfigError, match=message):
        load_config(write(tmp_path, MINIMAL.replace(old, new)))


def test_same_url_on_both_sides_is_rejected(tmp_path: Path) -> None:
    text = MINIMAL.replace("https://gitlab-b.example:8443", "http://GitLab-A.example")
    with pytest.raises(ConfigError, match="url 不能相同"):
        load_config(write(tmp_path, text))


def test_missing_side_table(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="缺少必填项 b"):
        load_config(write(tmp_path, MINIMAL.split("[sides.b]")[0]))


def test_proxy_per_side(tmp_path: Path) -> None:
    text = MINIMAL.replace('token = "tok-a"', 'token = "tok-a"\nproxy = "http://proxy-a:8080"')
    config = load_config(write(tmp_path, text))
    assert config.side_a.proxy == "http://proxy-a:8080"
    assert config.side_b.proxy is None


@pytest.mark.parametrize(
    "extra",
    [
        '[cache]\nmax_size = "lots"',
        "[cache]\nmax_size = 0",
        "[cache]\nbogus = 1",
        "[sync]\nobserve_concurrency = 0",
        "[sync]\nobserve_concurrency = true",
        "[sync]\nexecute_concurrency = 4",  # projects are executed one at a time: no such option
        "[network]\napi_timeout = 0",
        "[network]\napi_retries = -1",
        "[retention]\nstate_backups = 0",
        '[projects]\ninclude = "*"',
        "[projects]\nexclude = [1]",
        "bogus = 1",
        "sides = 3",
    ],
)
def test_invalid_other_sections(tmp_path: Path, extra: str) -> None:
    text = extra + "\n" + MINIMAL if extra.startswith(("bogus", "sides")) else MINIMAL + extra
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, text))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("100G", 100 * 1024**3),
        ("1.5T", int(1.5 * 1024**4)),
        ("512m", 512 * 1024**2),
        ("2GB", 2 * 1024**3),
        ("2 GiB", 2 * 1024**3),
        ("1024", 1024),
        (4096, 4096),
    ],
)
def test_parse_size(text: str | int, expected: int) -> None:
    assert parse_size(text) == expected


@pytest.mark.parametrize("bad", ["", "G", "-1G", "10X", "1..5G", True, -5])
def test_parse_size_rejects_garbage(bad: str | int) -> None:
    with pytest.raises(ValueError):
        parse_size(bad)


def test_project_filter_is_case_insensitive_and_slash_agnostic() -> None:
    f = ProjectsConfig(include=("Team/*", "tools"), exclude=("*/sandbox/*", "team/old"))
    assert f.matches("team/app")
    assert f.matches("TEAM/Sub/App")
    assert f.matches("tools")
    assert not f.matches("other/app")
    assert not f.matches("team/x/sandbox/y")
    assert not f.matches("team/old")


def test_template_parses_and_has_placeholders(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, render_template()))
    assert (config.side_a.name, config.side_b.name) == ("office", "lab")
    assert config.projects.include == ("*",)


def test_parse_config_uses_path_as_anchor(tmp_path: Path) -> None:
    raw = {
        "sides": {
            "a": {"name": "x", "url": "http://a", "token": "t"},
            "b": {"name": "y", "url": "http://b", "token": "t"},
        }
    }
    config = parse_config(raw, tmp_path / "cfg.toml")
    assert config.path == (tmp_path / "cfg.toml").resolve()


def test_user_config_path_per_platform(tmp_path: Path) -> None:
    local, xdg, home = (str(tmp_path / name) for name in ("local", "xdg", "home"))
    win = user_config_path({"LOCALAPPDATA": local}, "win32")
    assert win == Path(local) / "airtap-sync" / "config.toml"
    assert user_config_path({}, "win32") is None
    on_xdg = user_config_path({"XDG_CONFIG_HOME": xdg, "HOME": home}, "linux")
    assert on_xdg == Path(xdg) / "airtap-sync" / "config.toml"
    on_home = user_config_path({"XDG_CONFIG_HOME": "relative", "HOME": home}, "linux")
    assert on_home == Path(home) / ".config" / "airtap-sync" / "config.toml"
    assert user_config_path({}, "linux") is None


@pytest.fixture
def user_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A current directory and a per-user config directory, both empty, inside ``tmp_path``."""
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    home = tmp_path / "home"
    monkeypatch.setenv("LOCALAPPDATA", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    return home / "airtap-sync"


def test_find_config_prefers_the_explicit_path(user_dir: Path) -> None:
    write(Path.cwd(), MINIMAL)
    assert find_config(Path("elsewhere.toml")) == Path("elsewhere.toml")


def test_find_config_prefers_the_current_directory(user_dir: Path) -> None:
    user_dir.mkdir(parents=True)
    write(user_dir, MINIMAL)
    write(Path.cwd(), MINIMAL)
    assert find_config(None) == Path.cwd() / "config.toml"


def test_find_config_falls_back_to_the_user_directory(user_dir: Path) -> None:
    user_dir.mkdir(parents=True)
    write(user_dir, MINIMAL)
    assert find_config(None) == user_dir / "config.toml"


def test_find_config_lists_every_place_it_looked(user_dir: Path) -> None:
    with pytest.raises(ConfigError) as exc:
        find_config(None)
    assert str(Path.cwd() / "config.toml") in str(exc.value)
    assert str(user_dir / "config.toml") in str(exc.value)
    assert "config init" in str(exc.value)


def test_find_config_skips_the_user_directory_without_environment(
    user_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("LOCALAPPDATA", "XDG_CONFIG_HOME", "HOME"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ConfigError) as exc:
        find_config(None)
    assert str(user_dir) not in str(exc.value)
