"""Declarative, serialisable actions produced by the planners.

Nothing here talks to GitLab or git. Every action that changes a ref carries the value
the ref is expected to have *now* (``old`` / ``expected``), so an executor can apply it as a
compare-and-swap and simply skip it ("try again next run") when somebody got there first.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from airtap_sync.core.events import Outcome

A = "a"
B = "b"


def other(side: str) -> str:
    return B if side == A else A


@dataclass(frozen=True, slots=True)
class UpdateRef:
    """Create (``old`` is None), fast-forward or, for conflict branches only, force-update a ref.

    The new objects come from the other side (they are fetched into the cache first).
    """

    side: str
    ref: str
    old: str | None  # value the ref must have on ``side`` right now; None = must not exist
    new: str
    force: bool = False  # only conflict branches (airtap/conflict/...) may be updated non-ff
    conflict_source: str | None = None  # regular branch this conflict branch is about


@dataclass(frozen=True, slots=True)
class DeleteRef:
    side: str
    ref: str
    expected: str  # value the ref must have on ``side`` right now
    conflict_source: str | None = None


@dataclass(frozen=True, slots=True)
class ForgetConflict:
    """State only: a recorded conflict branch no longer exists on the side, drop the record."""

    side: str
    ref: str


Action = UpdateRef | DeleteRef | ForgetConflict


class Decision(StrEnum):
    SYNCED = "synced"  # both sides already agree
    GONE = "gone"  # deleted on both sides
    FAST_FORWARD = "fast-forward"  # one side is behind and gets brought up
    CREATE = "create"  # new on one side, copied to the other
    DELETE = "delete"  # deleted on one side, propagated to the other
    RESTORE = "restore"  # deleted on one side but changed on the other: the change wins
    CONFLICT = "conflict"  # diverged branch: the other side's version goes to a conflict branch
    TAG_CONFLICT = "tag-conflict"  # same tag name on different objects: nothing is touched
    CLEANUP = "cleanup"  # only conflict-branch housekeeping


@dataclass(frozen=True, slots=True)
class Issue:
    """Something a human should know about; ``outcome`` is ATTENTION or CONFLICT."""

    outcome: Outcome
    text: str


@dataclass(frozen=True, slots=True)
class RefPlan:
    """What to do about one ref of one project pair.

    ``actions`` run in order and stop at the first failure; the ``base`` change is applied only
    when all of them succeeded. ``housekeeping`` (conflict-branch maintenance) runs afterwards,
    each action on its own, and never blocks the base change.
    """

    ref: str
    decision: Decision
    actions: tuple[Action, ...] = ()
    housekeeping: tuple[Action, ...] = ()
    base_op: Literal["keep", "set", "clear"] = "keep"
    base_sha: str | None = None  # the new base value when ``base_op`` is "set"
    issues: tuple[Issue, ...] = ()

    @property
    def is_noop(self) -> bool:
        return not (self.actions or self.housekeeping or self.issues) and self.base_op == "keep"
