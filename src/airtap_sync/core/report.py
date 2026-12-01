"""Render a run's events as Markdown and HTML (the same content in both)."""

import html
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from airtap_sync.core.events import Event, ExitCode, Outcome, exit_code_for

_OUTCOME_LABEL = {
    Outcome.OK: "成功",
    Outcome.PLANNED: "计划",
    Outcome.SKIPPED: "跳过",
    Outcome.CONFLICT: "冲突",
    Outcome.ATTENTION: "需人工处理",
    Outcome.ERROR: "错误",
}

# Sections in display order; the ones a human must look at come first.
_SECTIONS: tuple[tuple[str, tuple[Outcome, ...]], ...] = (
    ("错误", (Outcome.ERROR,)),
    ("冲突", (Outcome.CONFLICT,)),
    ("需人工处理", (Outcome.ATTENTION,)),
    ("动作", (Outcome.OK, Outcome.PLANNED)),
    ("跳过（下次重试）", (Outcome.SKIPPED,)),
)

_COLUMNS = ("端", "对象", "动作", "结果", "说明")

_EXIT_LABEL = {
    ExitCode.OK: "成功",
    ExitCode.ATTENTION: "有冲突或需人工处理的事项",
    ExitCode.ERROR: "有错误",
}


@dataclass(frozen=True, slots=True)
class RunInfo:
    title: str
    version: str
    started_at: datetime
    finished_at: datetime
    dry_run: bool = False


@dataclass(frozen=True, slots=True)
class _Section:
    title: str
    rows: list[tuple[str, ...]]


def _fmt_time(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _summary_lines(run: RunInfo, events: Sequence[Event]) -> list[tuple[str, str]]:
    counts = Counter(e.outcome for e in events)
    totals = "、".join(f"{_OUTCOME_LABEL[o]} {counts[o]}" for o in Outcome if counts[o]) or "无事件"
    code = exit_code_for(events)
    return [
        ("版本", run.version),
        ("开始", _fmt_time(run.started_at)),
        ("结束", _fmt_time(run.finished_at)),
        ("耗时", f"{(run.finished_at - run.started_at).total_seconds():.0f} 秒"),
        ("模式", "dry-run（只规划，未执行）" if run.dry_run else "正式运行"),
        ("统计", totals),
        ("结果", f"{_EXIT_LABEL[code]}（退出码 {int(code)}）"),
    ]


def _sections(events: Sequence[Event]) -> list[_Section]:
    sections = []
    for title, outcomes in _SECTIONS:
        rows = [
            (e.side, e.subject, e.action, _OUTCOME_LABEL[e.outcome], e.detail)
            for e in events
            if e.outcome in outcomes
        ]
        if rows:
            sections.append(_Section(f"{title}（{len(rows)}）", rows))
    return sections


def _md_cell(text: str) -> str:
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\r", "").replace("\n", " ")


def render_markdown(run: RunInfo, events: Sequence[Event]) -> str:
    out = [f"# {run.title}", ""]
    out += [f"- **{key}**：{value}" for key, value in _summary_lines(run, events)]
    for section in _sections(events):
        out += ["", f"## {section.title}", ""]
        out.append("| " + " | ".join(_COLUMNS) + " |")
        out.append("|" + "---|" * len(_COLUMNS))
        out += ["| " + " | ".join(_md_cell(c) for c in row) + " |" for row in section.rows]
    return "\n".join(out) + "\n"


_CSS = (
    "body{font-family:sans-serif;margin:2em;}"
    "table{border-collapse:collapse;margin-bottom:1.5em;}"
    "th,td{border:1px solid #bbb;padding:4px 10px;text-align:left;vertical-align:top;}"
    "th{background:#f0f0f0;}"
)


def render_html(run: RunInfo, events: Sequence[Event]) -> str:
    esc = html.escape
    out = [
        "<!DOCTYPE html>",
        '<html lang="zh-CN">',
        f'<head><meta charset="utf-8"><title>{esc(run.title)}</title><style>{_CSS}</style></head>',
        "<body>",
        f"<h1>{esc(run.title)}</h1>",
        "<ul>",
    ]
    out += [f"<li><b>{esc(k)}</b>：{esc(v)}</li>" for k, v in _summary_lines(run, events)]
    out.append("</ul>")
    for section in _sections(events):
        out.append(f"<h2>{esc(section.title)}</h2>")
        out.append("<table>")
        out.append("<tr>" + "".join(f"<th>{esc(c)}</th>" for c in _COLUMNS) + "</tr>")
        for row in section.rows:
            out.append("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in row) + "</tr>")
        out.append("</table>")
    out += ["</body>", "</html>"]
    return "\n".join(out) + "\n"


def write_reports(directory: Path, run: RunInfo, events: Sequence[Event]) -> tuple[Path, Path]:
    """Write ``report-<start time>.md`` and ``.html`` into ``directory``."""
    directory.mkdir(parents=True, exist_ok=True)
    stem = f"report-{run.started_at:%Y%m%d-%H%M%S}"
    md_path = directory / f"{stem}.md"
    html_path = directory / f"{stem}.html"
    md_path.write_text(render_markdown(run, events), encoding="utf-8")
    html_path.write_text(render_html(run, events), encoding="utf-8")
    return md_path, html_path


def prune_reports(directory: Path, keep_days: int, *, now: datetime | None = None) -> int:
    """Delete report files older than ``keep_days`` days; returns how many files were removed."""
    if not directory.is_dir():
        return 0
    cutoff = (now or datetime.now()).timestamp() - keep_days * 86400
    removed = 0
    for path in directory.glob("report-*"):
        if path.suffix in (".md", ".html") and path.stat().st_mtime < cutoff:
            path.unlink(missing_ok=True)
            removed += 1
    return removed
