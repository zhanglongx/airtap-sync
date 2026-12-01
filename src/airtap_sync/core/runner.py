"""The shell around every command that does work: lock, state, backup, record, report, exit code.

Nothing here knows about git or GitLab; a command only supplies a function that returns the
events of its run.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from airtap_sync import __version__
from airtap_sync.core.config import Config
from airtap_sync.core.events import Event, ExitCode, Outcome, exit_code_for
from airtap_sync.core.lock import InstanceLock, InstanceLockError
from airtap_sync.core.report import RunInfo, prune_reports, write_reports
from airtap_sync.core.state import StateDb, StateError

log = logging.getLogger(__name__)


class RunnerError(Exception):
    """The run could not even start (another instance is running, state does not match)."""


@dataclass(frozen=True, slots=True)
class RunResult:
    exit_code: ExitCode
    events: list[Event]
    started_at: datetime
    finished_at: datetime
    report_md: Path | None = None
    report_html: Path | None = None


def run_command(
    config: Config,
    kind: str,
    work: Callable[[StateDb], list[Event]],
    *,
    title: str,
    dry_run: bool = False,
) -> RunResult:
    """Run ``work`` under the single-instance lock and record and report what it did."""
    try:
        lock = InstanceLock(config.lock_path)
        lock.acquire()
    except InstanceLockError as exc:
        raise RunnerError(str(exc)) from exc
    try:
        try:
            db = StateDb(config.state_db)
        except StateError as exc:
            raise RunnerError(str(exc)) from exc
        with db:
            try:
                db.bind_pairing(config.side_a.name, config.side_b.name)
            except StateError as exc:
                raise RunnerError(str(exc)) from exc
            return _run(config, db, kind, work, title, dry_run)
    finally:
        lock.release()


def _run(
    config: Config,
    db: StateDb,
    kind: str,
    work: Callable[[StateDb], list[Event]],
    title: str,
    dry_run: bool,
) -> RunResult:
    if not dry_run:
        db.backup(config.state_backup_dir, config.retention.state_backups)
    run_id = db.start_run(kind, __version__, dry_run)
    started = datetime.now()
    try:
        events = work(db)
    except Exception as exc:  # noqa: BLE001 - the run is reported, not lost
        log.exception("运行失败")
        events = [Event("", kind, "运行", Outcome.ERROR, f"运行失败：{exc}")]
    finished = datetime.now()

    code = exit_code_for(events)
    for event in events:
        db.record_event(run_id, event)
    db.finish_run(run_id, int(code))

    info = RunInfo(title, __version__, started, finished, dry_run)
    md, html = write_reports(config.reports_dir, info, events)
    prune_reports(config.reports_dir, config.retention.report_days)
    return RunResult(code, events, started, finished, md, html)


def summarize(result: RunResult) -> list[str]:
    """Console lines: totals, everything that needs a human, and where the report is."""
    counts: dict[Outcome, int] = {}
    for event in result.events:
        counts[event.outcome] = counts.get(event.outcome, 0) + 1
    totals = "，".join(f"{o.value} {n}" for o, n in sorted(counts.items(), key=lambda kv: kv[0]))
    seconds = (result.finished_at - result.started_at).total_seconds()
    lines = [f"完成，用时 {seconds:.0f} 秒；事件：{totals or '无'}"]
    for event in result.events:
        if event.outcome in (Outcome.ERROR, Outcome.CONFLICT, Outcome.ATTENTION):
            side = f"[{event.side}] " if event.side else ""
            lines.append(
                f"  {event.outcome.value}: {side}{event.subject} {event.action} {event.detail}"
            )
    if result.report_md is not None:
        lines.append(f"报告：{result.report_md}")
    return lines
