"""Command line entry point."""

import argparse
import logging
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from airtap_sync import __version__
from airtap_sync.core.config import (
    CONFIG_NAME,
    Config,
    ConfigError,
    find_config,
    load_config,
    render_template,
    user_config_path,
)
from airtap_sync.core.events import Event, ExitCode
from airtap_sync.core.log import setup_logging
from airtap_sync.core.runner import RunnerError, RunResult, run_command, summarize
from airtap_sync.core.state import StateDb

if TYPE_CHECKING:  # the git-sync modules are imported lazily, inside the commands that use them
    from airtap_sync.gitsync.cache import CacheManager
    from airtap_sync.gitsync.side import ApiSide
    from airtap_sync.gitsync.state import GitState

log = logging.getLogger(__name__)

Handler = Callable[[argparse.Namespace], int]
# What ``sync`` and ``baseline`` hand to the shared runner: config, state, cache and the two sides.
GitRunner = Callable[[Config, "GitState", "CacheManager", "Mapping[str, ApiSide]"], list[Event]]


def _load(args: argparse.Namespace) -> Config | None:
    """Load the config and attach the log file; prints the problem and returns None on failure."""
    try:
        config = load_config(find_config(args.config))
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return None
    setup_logging(
        verbose=args.verbose, log_dir=config.logs_dir, keep_days=config.retention.log_days
    )
    log.debug("配置文件：%s", config.path)
    return config


def _init_target(args: argparse.Namespace) -> Path:
    """Where ``config init`` writes: ``-c``, the user config directory, or the current one."""
    if args.config is not None:
        if args.user:
            raise ConfigError("-c 和 --user 不能同时使用")
        return args.config
    if not args.user:
        return Path.cwd() / CONFIG_NAME
    path = user_config_path()
    if path is None:
        variable = "LOCALAPPDATA" if sys.platform == "win32" else "HOME"
        raise ConfigError(f"无法确定用户配置目录：环境变量 {variable} 未设置")
    return path


def _config_init(args: argparse.Namespace) -> int:
    try:
        path = _init_target(args)
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return ExitCode.ERROR
    if path.exists() and not args.force:
        print(f"{path} 已存在；要覆盖请加 --force", file=sys.stderr)
        return ExitCode.ERROR
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_template(), encoding="utf-8", newline="\n")
    print(f"已生成配置模板：{path}\n请填写两端的地址和令牌，然后运行 config check 检查。")
    return ExitCode.OK


def _config_check(args: argparse.Namespace) -> int:
    from airtap_sync.gitsync.check import run_checks

    config = _load(args)
    if config is None:
        return ExitCode.ERROR
    print(f"配置文件：{config.path}")
    lines = run_checks(config)
    for line in lines:
        print(("[通过] " if line.ok else "[失败] ") + line.text)
    return ExitCode.OK if all(line.ok for line in lines) else ExitCode.ERROR


def _open_sides(config: Config) -> "dict[str, ApiSide]":
    """The two GitLab sides; a seam that tests replace with local fakes."""
    from airtap_sync.gitsync.side import GitLabSide

    return {
        "a": GitLabSide(config.side_a, config.network),
        "b": GitLabSide(config.side_b, config.network),
    }


def _open_report(path: Path) -> None:
    """Show the HTML report in the default browser; a seam that tests replace."""
    import webbrowser

    if not webbrowser.open(path.resolve().as_uri()):
        print(f"无法自动打开报告，请手动打开：{path}", file=sys.stderr)


def _run_git_command(
    args: argparse.Namespace, kind: str, title: str, run: GitRunner, *, open_report: bool = False
) -> int:
    """Shared by ``sync`` and ``baseline``: run ``run(config, state, cache, sides)``, reported."""
    from airtap_sync.gitsync.cache import CacheManager
    from airtap_sync.gitsync.state import GitState

    config = _load(args)
    if config is None:
        return ExitCode.ERROR
    dry_run = bool(getattr(args, "dry_run", False))

    def work(db: StateDb) -> list[Event]:
        state = GitState(db)
        cache = CacheManager(config.cache.dir, state, config.cache.max_size)
        if not dry_run:
            cache.clean_tmp()  # partial LFS downloads of an interrupted run
        sides = _open_sides(config)
        try:
            return run(config, state, cache, sides)
        finally:
            for side in sides.values():
                close = getattr(side, "close", None)
                if close:
                    close()

    try:
        result: RunResult = run_command(config, kind, work, title=title, dry_run=dry_run)
    except RunnerError as exc:
        print(f"无法运行：{exc}", file=sys.stderr)
        return ExitCode.ERROR
    for line in summarize(result):
        print(line)
    if open_report and result.report_html is not None:
        _open_report(result.report_html)
    return int(result.exit_code)


def _sync(args: argparse.Namespace) -> int:
    from airtap_sync.gitsync.engine import SyncEngine

    def run(
        config: Config, state: "GitState", cache: "CacheManager", sides: "Mapping[str, ApiSide]"
    ) -> list[Event]:
        engine = SyncEngine(config, state, cache, sides, dry_run=args.dry_run)
        return engine.run(args.project or ())

    title = "同步报告（dry-run）" if args.dry_run else "同步报告"
    return _run_git_command(args, "sync", title, run, open_report=args.open_report)


def _baseline(args: argparse.Namespace) -> int:
    from airtap_sync.gitsync.baseline import run_baseline

    def run(
        config: Config, state: "GitState", cache: "CacheManager", sides: "Mapping[str, ApiSide]"
    ) -> list[Event]:
        return run_baseline(config, state, sides, only=args.project or ())

    return _run_git_command(args, "baseline", "基准快照报告", run)


def _open_existing_state(config: Config) -> StateDb | None:
    """The state database if there is one; read-only commands must not create it."""
    if not config.state_db.exists():
        print("还没有运行过（找不到状态库）。先运行 baseline 或 sync。")
        return None
    return StateDb(config.state_db)


def _status(args: argparse.Namespace) -> int:
    from airtap_sync.gitsync.status import status_lines

    config = _load(args)
    if config is None:
        return ExitCode.ERROR
    db = _open_existing_state(config)
    if db is None:
        return ExitCode.OK
    with db:
        for line in status_lines(config, db):
            print(line)
    return ExitCode.OK


def _cache_command(args: argparse.Namespace) -> int:
    from airtap_sync.core.config import format_size
    from airtap_sync.core.lock import InstanceLock, InstanceLockError
    from airtap_sync.gitsync.cache import CacheManager, remove_tree
    from airtap_sync.gitsync.state import GitState
    from airtap_sync.gitsync.status import cache_list_lines

    config = _load(args)
    if config is None:
        return ExitCode.ERROR
    db = _open_existing_state(config)
    if db is None:
        return ExitCode.OK
    with db:
        if args.subcommand == "list":
            for line in cache_list_lines(config, db):
                print(line)
            return ExitCode.OK
        try:  # changing the cache under a running sync would corrupt it
            lock = InstanceLock(config.lock_path)
            lock.acquire()
        except InstanceLockError as exc:
            print(f"无法运行：{exc}", file=sys.stderr)
            return ExitCode.ERROR
        try:
            cache = CacheManager(config.cache.dir, GitState(db), config.cache.max_size)
            if args.subcommand == "clear":
                removed = cache.clear()
                print(f"已清空缓存：删除 {len(removed)} 个仓库")
            else:  # gc
                evicted = cache.evict()
                orphans = cache.orphans()
                for path in orphans:
                    remove_tree(path)
                cache.clean_tmp()
                total = format_size(GitState(db).total_cache_size())
                print(
                    f"缓存整理完成：淘汰 {len(evicted)} 个仓库，清理 {len(orphans)} 个无主目录，"
                    f"当前 {total}（上限 {format_size(config.cache.max_size)}）"
                )
        finally:
            lock.release()
    return ExitCode.OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="airtap-sync",
        description="在两个物理隔离的网络之间同步 GitLab 仓库（分支、tag、LFS 对象）。",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        help=f"配置文件路径（默认依次查找当前目录和用户配置目录下的 {CONFIG_NAME}）",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")

    commands = parser.add_subparsers(dest="command", metavar="<命令>", required=True)

    config = commands.add_parser("config", help="配置文件相关命令")
    config_cmds = config.add_subparsers(dest="subcommand", metavar="<子命令>", required=True)
    config_init = config_cmds.add_parser("init", help="生成配置模板")
    config_init.add_argument("--force", action="store_true", help="覆盖已存在的配置文件")
    config_init.add_argument(
        "--user", action="store_true", help="写到用户配置目录（默认写到当前目录）"
    )
    config_init.set_defaults(func=_config_init)
    config_cmds.add_parser("check", help="检查两侧连通性、token、权限摘要、git 版本").set_defaults(
        func=_config_check
    )

    baseline = commands.add_parser("baseline", help="整机备份恢复后，用两侧当前状态初始化基准快照")
    baseline.add_argument(
        "--project", action="append", metavar="GLOB", help="只处理路径匹配的工程，可重复使用"
    )
    baseline.set_defaults(func=_baseline)

    sync = commands.add_parser("sync", help="执行一次同步")
    sync.add_argument("--dry-run", action="store_true", help="只观察和规划，输出将要做的动作")
    sync.add_argument(
        "--project",
        action="append",
        metavar="GLOB",
        help="只处理路径匹配的工程，可重复使用",
    )
    sync.add_argument(
        "--open-report", action="store_true", help="完成后用默认浏览器打开本次的 HTML 报告"
    )
    sync.set_defaults(func=_sync)

    commands.add_parser("status", help="上次运行摘要、未解决冲突、暂停的工程").set_defaults(
        func=_status
    )

    cache = commands.add_parser("cache", help="缓存管理")
    cache_cmds = cache.add_subparsers(dest="subcommand", metavar="<子命令>", required=True)
    cache_cmds.add_parser("list", help="列出缓存").set_defaults(func=_cache_command)
    cache_cmds.add_parser("gc", help="按 LRU 淘汰到上限以内，并清理无主目录").set_defaults(
        func=_cache_command
    )
    cache_cmds.add_parser("clear", help="清空缓存（固定的条目除外）").set_defaults(
        func=_cache_command
    )

    return parser


def _harden_stdio() -> None:
    """Never let an unencodable character (e.g. on a GBK console) crash the program."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="replace")


def main(argv: Sequence[str] | None = None) -> int:
    _harden_stdio()
    args = build_parser().parse_args(argv)
    setup_logging(verbose=args.verbose)
    handler: Handler = args.func
    return int(handler(args))
