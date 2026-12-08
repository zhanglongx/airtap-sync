"""TOML configuration: loading, validation and derived paths.

All relative paths are resolved against the directory of the config file (the
data directory, for everything below it), so a config folder can be moved as a whole.
Unknown keys are rejected to catch typos early. Without ``-c`` the config file is looked for in
the current directory, then in the per-user config directory.
"""

import codecs
import os
import re
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SIDE_KEYS = ("a", "b")
CONFIG_NAME = "config.toml"
APP_DIR = "airtap-sync"  # sub-directory of the per-user config directory

# Side names end up in branch names (airtap/conflict/<name>/<branch>) and file names.
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMGT]?)(?:I?B)?\s*$", re.IGNORECASE)
_UNITS = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


class ConfigError(Exception):
    """The configuration file is missing, malformed or invalid."""


def parse_size(value: str | int) -> int:
    """Parse sizes like ``100G``, ``1.5T``, ``512MB`` or a plain byte count (binary units)."""
    if isinstance(value, bool):
        raise ValueError(f"无效的大小：{value!r}")
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f"大小不能为负：{value}")
        return value
    match = _SIZE_RE.match(value)
    if not match:
        raise ValueError(f"无效的大小：{value!r}（示例：100G、512M）")
    number, unit = match.groups()
    return int(float(number) * _UNITS[unit.upper()])


def format_size(size: int) -> str:
    """Human-readable binary size, e.g. ``1.5 GiB``."""
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    raise AssertionError("unreachable")


@dataclass(frozen=True, slots=True)
class SideConfig:
    key: str  # "a" or "b"
    name: str  # short name used in conflict branch names and reports
    url: str  # GitLab base URL without trailing slash
    token: str = field(repr=False)
    proxy: str | None = None

    @property
    def api_url(self) -> str:
        return f"{self.url}/api/v4"

    def repo_url(self, path_with_namespace: str) -> str:
        """Clone URL built from the configured base URL (never from the API's own URLs)."""
        return f"{self.url}/{path_with_namespace}.git"


@dataclass(frozen=True, slots=True)
class ProjectsConfig:
    include: tuple[str, ...] = ("*",)
    exclude: tuple[str, ...] = ()

    def matches(self, path_with_namespace: str) -> bool:
        """Case-insensitive glob match; ``*`` also matches ``/``."""
        path = path_with_namespace.lower()
        if not any(fnmatchcase(path, p.lower()) for p in self.include):
            return False
        return not any(fnmatchcase(path, p.lower()) for p in self.exclude)


@dataclass(frozen=True, slots=True)
class CacheConfig:
    dir: Path
    max_size: int = 100 * 1024**3


@dataclass(frozen=True, slots=True)
class SyncConfig:
    observe_concurrency: int = 8


@dataclass(frozen=True, slots=True)
class NetworkConfig:
    api_timeout: float = 30.0  # seconds per API request
    api_retries: int = 3
    git_low_speed_limit: int = 1000  # bytes/s below which a git transfer counts as stalled...
    git_low_speed_time: int = 60  # ...for this many seconds


@dataclass(frozen=True, slots=True)
class RetentionConfig:
    log_days: int = 30
    report_days: int = 90
    state_backups: int = 7


@dataclass(frozen=True, slots=True)
class Config:
    path: Path
    data_dir: Path
    side_a: SideConfig
    side_b: SideConfig
    projects: ProjectsConfig
    cache: CacheConfig
    sync: SyncConfig
    network: NetworkConfig
    retention: RetentionConfig

    @property
    def state_db(self) -> Path:
        return self.data_dir / "state.db"

    @property
    def state_backup_dir(self) -> Path:
        return self.data_dir / "state-backups"

    @property
    def reports_dir(self) -> Path:
        return self.data_dir / "reports"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def lock_path(self) -> Path:
        return self.data_dir / "airtap-sync.lock"

    def side(self, key: str) -> SideConfig:
        return self.side_a if key == "a" else self.side_b


def _table(
    data: Mapping[str, Any], where: str, allowed: set[str], required: set[str] | None = None
) -> Mapping[str, Any]:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ConfigError(f"{where}：未知的配置项 {', '.join(unknown)}")
    for key in sorted(required or ()):
        if key not in data:
            raise ConfigError(f"{where}：缺少必填项 {key}")
    return data


def _sub(data: Mapping[str, Any], key: str, where: str) -> Mapping[str, Any]:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"{where}{key} 应当是一个表")
    return value


def _string(data: Mapping[str, Any], key: str, where: str, default: str | None = None) -> str:
    value = data.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}.{key} 应当是非空字符串")
    return value.strip()


def _int(data: Mapping[str, Any], key: str, where: str, default: int, minimum: int) -> int:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ConfigError(f"{where}.{key} 应当是不小于 {minimum} 的整数")
    return value


def _number(data: Mapping[str, Any], key: str, where: str, default: float, minimum: float) -> float:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float) or value < minimum:
        raise ConfigError(f"{where}.{key} 应当是不小于 {minimum:g} 的数字")
    return float(value)


def _str_list(
    data: Mapping[str, Any], key: str, where: str, default: tuple[str, ...]
) -> tuple[str, ...]:
    value = data.get(key, list(default))
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ConfigError(f"{where}.{key} 应当是字符串列表")
    return tuple(v.strip() for v in value)


def _parse_url(value: str, where: str) -> str:
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.query or parts.fragment:
        raise ConfigError(f"{where} 应当是 http:// 或 https:// 开头的地址，当前为 {value!r}")
    if parts.username or parts.password:
        raise ConfigError(f"{where} 不能包含用户名或密码，令牌请写在 token 里")
    return value.rstrip("/")


def _parse_side(key: str, data: Mapping[str, Any]) -> SideConfig:
    where = f"sides.{key}"
    _table(data, where, {"name", "url", "token", "proxy"}, {"name", "url", "token"})
    name = _string(data, "name", where)
    if not _NAME_RE.match(name) or ".." in name or name.endswith(".lock"):
        raise ConfigError(f"{where}.name 只能包含字母、数字、点、下划线和连字符：{name!r}")
    url = _parse_url(_string(data, "url", where), f"{where}.url")
    token = _string(data, "token", where)
    proxy = None
    if "proxy" in data and data["proxy"] != "":
        proxy = _parse_url(_string(data, "proxy", where), f"{where}.proxy")
    return SideConfig(key=key, name=name, url=url, token=token, proxy=proxy)


def parse_config(raw: Mapping[str, Any], path: Path) -> Config:
    """Validate an already-parsed TOML document; ``path`` anchors relative paths."""
    _table(
        raw, "配置文件", {"data_dir", "sides", "projects", "cache", "sync", "network", "retention"}
    )
    base = path.resolve().parent

    data_dir = base / _string(raw, "data_dir", "配置文件", ".")

    sides = _sub(raw, "sides", "")
    _table(sides, "sides", set(SIDE_KEYS), set(SIDE_KEYS))
    side_a = _parse_side("a", _sub(sides, "a", "sides."))
    side_b = _parse_side("b", _sub(sides, "b", "sides."))
    if side_a.name.lower() == side_b.name.lower():
        raise ConfigError("sides.a.name 和 sides.b.name 不能相同")
    if side_a.url.lower() == side_b.url.lower():
        raise ConfigError("sides.a.url 和 sides.b.url 不能相同")

    projects_raw = _table(_sub(raw, "projects", ""), "projects", {"include", "exclude"})
    projects = ProjectsConfig(
        include=_str_list(projects_raw, "include", "projects", ("*",)),
        exclude=_str_list(projects_raw, "exclude", "projects", ()),
    )

    cache_raw = _table(_sub(raw, "cache", ""), "cache", {"dir", "max_size"})
    try:
        max_size = parse_size(cache_raw.get("max_size", "100G"))
    except ValueError as exc:
        raise ConfigError(f"cache.max_size：{exc}") from exc
    if max_size <= 0:
        raise ConfigError("cache.max_size 必须大于 0")
    cache = CacheConfig(
        dir=data_dir / _string(cache_raw, "dir", "cache", "cache"), max_size=max_size
    )

    sync_raw = _table(_sub(raw, "sync", ""), "sync", {"observe_concurrency"})
    sync = SyncConfig(
        observe_concurrency=_int(sync_raw, "observe_concurrency", "sync", 8, 1),
    )

    net_raw = _table(
        _sub(raw, "network", ""),
        "network",
        {"api_timeout", "api_retries", "git_low_speed_limit", "git_low_speed_time"},
    )
    network = NetworkConfig(
        api_timeout=_number(net_raw, "api_timeout", "network", 30.0, 1),
        api_retries=_int(net_raw, "api_retries", "network", 3, 0),
        git_low_speed_limit=_int(net_raw, "git_low_speed_limit", "network", 1000, 1),
        git_low_speed_time=_int(net_raw, "git_low_speed_time", "network", 60, 1),
    )

    ret_raw = _table(
        _sub(raw, "retention", ""), "retention", {"log_days", "report_days", "state_backups"}
    )
    retention = RetentionConfig(
        log_days=_int(ret_raw, "log_days", "retention", 30, 1),
        report_days=_int(ret_raw, "report_days", "retention", 90, 1),
        state_backups=_int(ret_raw, "state_backups", "retention", 7, 1),
    )

    return Config(
        path=path.resolve(),
        data_dir=data_dir,
        side_a=side_a,
        side_b=side_b,
        projects=projects,
        cache=cache,
        sync=sync,
        network=network,
        retention=retention,
    )


def user_config_path(
    env: Mapping[str, str] | None = None, platform: str | None = None
) -> Path | None:
    """``config.toml`` in the per-user config directory, or None if the environment has no home.

    Windows: ``%LOCALAPPDATA%\\airtap-sync``; elsewhere ``$XDG_CONFIG_HOME/airtap-sync``
    (``~/.config/airtap-sync`` when unset). The extra ``airtap-sync`` level matters because the
    data directory defaults to the directory of the config file.
    """
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    if platform == "win32":
        base = env.get("LOCALAPPDATA")
        return Path(base) / APP_DIR / CONFIG_NAME if base else None
    xdg = env.get("XDG_CONFIG_HOME")
    if xdg and Path(xdg).is_absolute():  # the XDG spec says to ignore relative values
        return Path(xdg) / APP_DIR / CONFIG_NAME
    home = env.get("HOME")
    return Path(home) / ".config" / APP_DIR / CONFIG_NAME if home else None


def config_candidates() -> list[Path]:
    """Where a config file is looked for when none is given, in order."""
    candidates = [Path.cwd() / CONFIG_NAME]
    user = user_config_path()
    if user is not None:
        candidates.append(user)
    return candidates


def find_config(explicit: Path | None) -> Path:
    """The config file to use: ``explicit`` as is, else the first candidate that exists."""
    if explicit is not None:
        return explicit
    candidates = config_candidates()
    for path in candidates:
        if path.is_file():
            return path
    tried = "\n".join(f"  {path}" for path in candidates)
    raise ConfigError(f"找不到配置文件，查找过：\n{tried}\n可以用 config init 生成模板")


def load_config(path: Path) -> Config:
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        raise ConfigError(f"找不到配置文件：{path}（可以用 config init 生成模板）") from None
    except OSError as exc:
        raise ConfigError(f"无法读取配置文件 {path}：{exc}") from exc
    content = content.removeprefix(codecs.BOM_UTF8)  # Notepad on Windows likes to add one
    try:
        raw = tomllib.loads(content.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise ConfigError(f"配置文件 {path} 不是 UTF-8 编码") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"配置文件 {path} 格式错误：{exc}") from exc
    return parse_config(raw, path)


def render_template() -> str:
    """Config template written by ``config init``; it parses as is (with placeholder values)."""
    return """\
# airtap-sync 配置文件（TOML，UTF-8 编码）
# 相对路径都以本文件所在目录为基准。

# 状态库、缓存、报告、日志所在目录，默认就是本文件所在目录。
# data_dir = "."

# 两端各一个简短的名字，用于冲突分支名（airtap/conflict/<对端名>/<分支>）、报告和日志。
# 名字投入使用后不要再改，否则已有的冲突分支和状态库会对不上。
[sides.a]
name = "office"
url = "http://gitlab-a.example"
token = "glpat-replace-me"      # Personal Access Token，需要 api 范围
# proxy = "http://proxy-a:8080"  # 访问这一端需要代理时填写；不填则忽略系统代理

[sides.b]
name = "lab"
url = "http://gitlab-b.example"
token = "glpat-replace-me"
# proxy = "http://proxy-b:8080"

# 工程路径（群组/工程）的通配符过滤，不区分大小写，* 也匹配 /。
[projects]
include = ["*"]
exclude = []

[cache]
dir = "cache"
max_size = "100G"       # 超过后按最近最少使用淘汰；支持 K/M/G/T

# [sync]
# observe_concurrency = 8   # 观察阶段（ls-remote）并发数；执行阶段（fetch/LFS/push）逐个工程串行

# [network]
# api_timeout = 30          # 单次 API 请求超时（秒）
# api_retries = 3
# git_low_speed_limit = 1000  # git 传输速度低于该值（字节/秒）持续 git_low_speed_time 秒即判定卡死
# git_low_speed_time = 60

# [retention]
# log_days = 30
# report_days = 90
# state_backups = 7         # 每次运行前备份 state.db，保留份数
"""
