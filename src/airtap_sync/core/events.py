"""Generic event model shared by every kind of sync (git today, files later).

An event is described by (side, subject, action, outcome, detail) and never
mentions projects or branches, so one report format serves all of them.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import IntEnum, StrEnum


class Outcome(StrEnum):
    OK = "ok"  # the action was carried out
    PLANNED = "planned"  # dry-run: the action would be carried out
    SKIPPED = "skipped"  # lost a race or nothing to do; will be retried next run
    CONFLICT = "conflict"  # both sides diverged; needs a human
    ATTENTION = "attention"  # reported only (deleted/renamed project, archived, ...)
    ERROR = "error"  # the action failed


class ExitCode(IntEnum):
    OK = 0
    ATTENTION = 1  # conflicts or other things that need a human
    ERROR = 2


@dataclass(frozen=True, slots=True)
class Event:
    side: str  # side name from the config, or "" when not tied to one side
    subject: str  # what was acted on, e.g. "group/proj refs/heads/main"
    action: str  # what was done, e.g. "fast-forward"
    outcome: Outcome
    detail: str = ""


def exit_code_for(events: Iterable[Event]) -> ExitCode:
    """Map the outcomes of a run to a process exit code (errors win over conflicts)."""
    code = ExitCode.OK
    for event in events:
        if event.outcome is Outcome.ERROR:
            return ExitCode.ERROR
        if event.outcome in (Outcome.CONFLICT, Outcome.ATTENTION):
            code = ExitCode.ATTENTION
    return code
