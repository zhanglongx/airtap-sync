"""Text for ``status`` and ``cache list``: what the state database knows."""

from datetime import datetime

from airtap_sync.core.config import Config, format_size
from airtap_sync.core.events import ExitCode, Outcome
from airtap_sync.core.state import StateDb
from airtap_sync.gitsync.cache import CacheManager
from airtap_sync.gitsync.state import GitState

_EXIT_TEXT = {
    ExitCode.OK: "成功",
    ExitCode.ATTENTION: "有冲突或需人工处理的事项",
    ExitCode.ERROR: "有错误",
}
_NEEDS_HUMAN = (Outcome.ERROR, Outcome.CONFLICT, Outcome.ATTENTION)


def _local(timestamp: str | None) -> str:
    if not timestamp:
        return "未完成"
    return datetime.fromisoformat(timestamp).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def status_lines(config: Config, db: StateDb) -> list[str]:
    git = GitState(db)
    pairs = git.list_pairs()
    paused = [p for p in pairs if p.paused]
    names = f"{config.side_a.name} <-> {config.side_b.name}"
    lines = [f"{names}：{len(pairs)} 个工程对，暂停 {len(paused)} 个"]

    run = db.last_run("sync", dry_run=False)
    if run is None:
        lines.append("还没有执行过真正的同步（sync）")
    else:
        events = db.run_events(run["id"])
        counts: dict[Outcome, int] = {}
        for event in events:
            counts[event.outcome] = counts.get(event.outcome, 0) + 1
        totals = "，".join(f"{o.value} {n}" for o, n in sorted(counts.items())) or "无事件"
        code = ExitCode(run["exit_code"]) if run["exit_code"] is not None else None
        result = _EXIT_TEXT[code] if code is not None else "未正常结束"
        lines.append(f"上次同步：{_local(run['started_at'])}，结果：{result}；事件：{totals}")
        problems = [e for e in events if e.outcome in _NEEDS_HUMAN]
        if problems:
            lines.append("  需要处理的事项：")
            for e in problems:
                side = f"[{e.side}] " if e.side else ""
                lines.append(f"    {e.outcome.value}: {side}{e.subject} {e.action} {e.detail}")

    conflicts = [(p, c) for p in pairs for c in git.get_conflict_refs(p.id)]
    if conflicts:
        lines.append(f"未解决的冲突分支（{len(conflicts)}）：")
        for pair, c in conflicts:
            side = config.side(c.side).name
            lines.append(f"  {pair.a_path} {c.source_ref}（{side} 端的 {c.ref}）")
    if paused:
        lines.append(f"暂停的工程（{len(paused)}）：")
        for pair in paused:
            lines.append(f"  {pair.a_path}：{pair.paused_reason or '一端的工程已删除'}")

    total = git.total_cache_size()
    entries = len(git.list_cache_lru())
    limit = format_size(config.cache.max_size)
    lines.append(f"缓存：{entries} 个仓库，共 {format_size(total)}，上限 {limit}")
    return lines


def cache_list_lines(config: Config, db: StateDb) -> list[str]:
    git = GitState(db)
    cache = CacheManager(config.cache.dir, git, config.cache.max_size)
    paths = {p.id: p.a_path for p in git.list_pairs()}
    entries = git.list_cache_lru()
    lines = [f"缓存目录：{config.cache.dir}"]
    # most recently used first, like a user would expect from a "recent" list
    for entry in reversed(entries):
        mark = " [固定]" if entry.pinned else ""
        lines.append(
            f"  {entry.pair_id:>5}  {format_size(entry.size_bytes):>10}  "
            f"{_local(entry.last_used)}  {paths.get(entry.pair_id, '?')}{mark}"
        )
    total = git.total_cache_size()
    limit = format_size(config.cache.max_size)
    lines.append(f"合计 {len(entries)} 个仓库，{format_size(total)} / 上限 {limit}")
    orphans = cache.orphans()
    if orphans:
        names = "、".join(p.name for p in orphans)
        lines.append(f"无主目录 {len(orphans)} 个（cache gc 会清理）：{names}")
    return lines
