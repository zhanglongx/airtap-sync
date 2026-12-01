from datetime import datetime
from pathlib import Path

from airtap_sync.core.events import Event, Outcome
from airtap_sync.core.report import RunInfo, render_html, render_markdown, write_reports

RUN = RunInfo(
    title="同步报告",
    version="0.1.0",
    started_at=datetime(2026, 12, 1, 9, 30, 0),
    finished_at=datetime(2026, 12, 1, 9, 31, 5),
)

EVENTS = [
    Event("office", "g/p refs/heads/main", "fast-forward", Outcome.OK, "abc..def"),
    Event(
        "lab",
        "g/q refs/heads/dev",
        "diverged",
        Outcome.CONFLICT,
        "pushed to airtap/conflict/office/dev",
    ),
    Event("", "g/r", "push", Outcome.ERROR, "a | b\nsecond line <x>"),
    Event("lab", "g/s refs/heads/x", "fast-forward", Outcome.SKIPPED, "target moved"),
]


def test_markdown_has_summary_and_sections_in_priority_order() -> None:
    text = render_markdown(RUN, EVENTS)
    assert text.startswith("# 同步报告\n")
    assert "耗时**：65 秒" in text
    assert "退出码 2" in text
    order = [text.index(f"## {t}") for t in ("错误", "冲突", "动作", "跳过")]
    assert order == sorted(order)
    assert "需人工处理（" not in text  # empty sections are omitted


def test_markdown_escapes_pipes_and_newlines() -> None:
    text = render_markdown(RUN, EVENTS)
    assert "a \\| b second line <x>" in text


def test_html_escapes_and_declares_utf8() -> None:
    text = render_html(RUN, EVENTS)
    assert '<meta charset="utf-8">' in text
    assert "&lt;x&gt;" in text
    assert "<x>" not in text


def test_dry_run_is_stated() -> None:
    dry = RunInfo(RUN.title, RUN.version, RUN.started_at, RUN.finished_at, dry_run=True)
    assert "dry-run" in render_markdown(dry, [])
    assert "无事件" in render_markdown(dry, [])


def test_write_reports_creates_both_files_as_utf8(tmp_path: Path) -> None:
    md, html = write_reports(tmp_path / "reports", RUN, EVENTS)
    assert md.name == "report-20261201-093000.md"
    assert html.name == "report-20261201-093000.html"
    assert "同步报告" in md.read_text(encoding="utf-8")
    assert "同步报告" in html.read_text(encoding="utf-8")
