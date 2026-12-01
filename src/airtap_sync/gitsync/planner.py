"""Ref-level planner: three-way comparison of base / side A / side B (docs/dev-plan.md 2.2-2.4).

``plan_refs`` is a pure function. Its inputs are snapshots plus an ancestry oracle, it never
touches GitLab or git, and it never creates commits: it only decides which refs move where.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field

from airtap_sync.core.events import Outcome
from airtap_sync.gitsync.actions import (
    A,
    Action,
    B,
    Decision,
    DeleteRef,
    ForgetConflict,
    Issue,
    RefPlan,
    UpdateRef,
)

HEADS = "refs/heads/"
TAGS = "refs/tags/"
OWN_NAMESPACE = "refs/heads/airtap/"  # owned by the program, never synced as regular branches
CONFLICT_PREFIX = "refs/heads/airtap/conflict/"

# is_ancestor(old, new): old is reachable from new (a commit counts as its own ancestor).
Ancestry = Callable[[str, str], bool]


@dataclass(frozen=True, slots=True)
class ConflictRecord:
    """A conflict branch the program created, with the value it pushed (from the state db)."""

    source_ref: str  # the regular branch that diverged
    sha: str


@dataclass(frozen=True, slots=True)
class RefPlanInput:
    name_a: str
    name_b: str
    base: Mapping[str, str]  # ref -> value both sides had at the last successful sync
    a: Mapping[str, str]  # heads and tags of side A (ref -> sha; tags -> tag object)
    b: Mapping[str, str]
    # (side, conflict branch ref) -> record; only branches the program itself created.
    conflicts: Mapping[tuple[str, str], ConflictRecord] = field(default_factory=dict)


def is_regular_ref(ref: str) -> bool:
    """Branches outside ``airtap/`` and all tags take part in the normal sync."""
    return ref.startswith(TAGS) or (ref.startswith(HEADS) and not ref.startswith(OWN_NAMESPACE))


def conflict_ref_name(version_owner: str, ref: str) -> str:
    """Name of the conflict branch holding ``version_owner``'s version of branch ``ref``."""
    return f"{CONFLICT_PREFIX}{version_owner}/{ref.removeprefix(HEADS)}"


def _short(sha: str | None) -> str:
    return "不存在" if sha is None else sha[:8]


def plan_refs(inp: RefPlanInput, is_ancestor: Ancestry) -> list[RefPlan]:
    """Plan every ref of one project pair; refs that need nothing are left out."""
    refs: set[str] = {r for r in (*inp.base, *inp.a, *inp.b) if is_regular_ref(r)}
    refs |= {rec.source_ref for rec in inp.conflicts.values()}
    plans = []
    for ref in sorted(refs):
        plan = _plan_ref(ref, inp, is_ancestor)
        if plan is not None:
            plans.append(plan)
    return plans


def _plan_ref(ref: str, inp: RefPlanInput, is_ancestor: Ancestry) -> RefPlan | None:
    base, a, b = inp.base.get(ref), inp.a.get(ref), inp.b.get(ref)
    if ref.startswith(TAGS):
        plan = _plan_tag(ref, base, a, b)
    elif ref.startswith(HEADS):
        plan = _plan_branch(ref, base, a, b, is_ancestor)
    else:  # a conflict record pointing at something that is not a branch: only clean up
        plan = None
    if ref.startswith(HEADS):
        plan = _with_conflict_branches(plan, ref, a, b, inp)
    return plan


def _plan_branch(
    ref: str, base: str | None, a: str | None, b: str | None, is_ancestor: Ancestry
) -> RefPlan | None:
    if a is None and b is None:
        return None if base is None else RefPlan(ref, Decision.GONE, base_op="clear")
    if a == b:
        return None if base == a else RefPlan(ref, Decision.SYNCED, base_op="set", base_sha=a)
    if a is None or b is None:
        return _plan_one_sided(ref, base, a, b)

    # Both sides have the branch, with different values.
    if base == a:  # only B moved: B must be a descendant, otherwise B was rewritten or reset
        return _fast_forward(ref, A, a, b) if is_ancestor(a, b) else _diverged(ref, a, b)
    if base == b:
        return _fast_forward(ref, B, b, a) if is_ancestor(b, a) else _diverged(ref, a, b)
    # Both moved (or there is no base): the one that is behind catches up if possible.
    if is_ancestor(a, b):
        return _fast_forward(ref, A, a, b)
    if is_ancestor(b, a):
        return _fast_forward(ref, B, b, a)
    return _diverged(ref, a, b)


def _fast_forward(ref: str, side: str, old: str, new: str) -> RefPlan:
    return RefPlan(
        ref,
        Decision.FAST_FORWARD,
        actions=(UpdateRef(side, ref, old, new),),
        base_op="set",
        base_sha=new,
    )


def _diverged(ref: str, a: str, b: str) -> RefPlan:
    text = f"分叉：A 端 {_short(a)}，B 端 {_short(b)}（两侧原分支不动，对端版本会推到冲突分支）"
    return RefPlan(ref, Decision.CONFLICT, issues=(Issue(Outcome.CONFLICT, text),))


def _plan_one_sided(ref: str, base: str | None, a: str | None, b: str | None) -> RefPlan:
    """The ref exists on one side only: new there, deleted on the other, or changed vs deleted."""
    present, absent = (A, B) if b is None else (B, A)
    value = a if present == A else b
    assert value is not None
    if base == value:  # unchanged since the last sync, so the other side deleted it
        return RefPlan(
            ref,
            Decision.DELETE,
            actions=(DeleteRef(present, ref, value),),
            base_op="clear",
        )
    create = UpdateRef(absent, ref, None, value)
    if base is None:
        return RefPlan(ref, Decision.CREATE, actions=(create,), base_op="set", base_sha=value)
    side_name = "A" if absent == A else "B"
    issue = Issue(
        Outcome.ATTENTION,
        f"{side_name} 端删除了它，但另一端有新的修改（{_short(value)}）：按“修改优先”恢复",
    )
    return RefPlan(
        ref, Decision.RESTORE, actions=(create,), base_op="set", base_sha=value, issues=(issue,)
    )


def _plan_tag(ref: str, base: str | None, a: str | None, b: str | None) -> RefPlan | None:
    """Tags are never overwritten: new ones are copied, deletions follow, differences reported."""
    if a is not None and b is not None and a != b:
        text = f"同名 tag 在两端指向不同对象：A 端 {_short(a)}，B 端 {_short(b)}（两侧都不改）"
        return RefPlan(ref, Decision.TAG_CONFLICT, issues=(Issue(Outcome.CONFLICT, text),))
    return _plan_branch(ref, base, a, b, _never_ancestor)


def _never_ancestor(old: str, new: str) -> bool:
    raise AssertionError("tags are never compared by ancestry")


# -- conflict branches (2.3) -------------------------------------------------


def _with_conflict_branches(
    plan: RefPlan | None, ref: str, a: str | None, b: str | None, inp: RefPlanInput
) -> RefPlan | None:
    """Add the conflict-branch maintenance that goes with the decision about ``ref``."""
    if plan is not None and plan.decision is Decision.CONFLICT:
        assert a is not None and b is not None
        actions, issues = _maintain_conflict_branches(ref, a, b, inp)
    else:
        actions, issues = _clean_up_conflict_branches(ref, inp)
    if not actions and not issues:
        return plan
    if plan is None:
        return RefPlan(ref, Decision.CLEANUP, housekeeping=actions, issues=issues)
    return RefPlan(
        plan.ref,
        plan.decision,
        actions=plan.actions,
        housekeeping=actions,
        base_op=plan.base_op,
        base_sha=plan.base_sha,
        issues=(*plan.issues, *issues),
    )


def _maintain_conflict_branches(
    ref: str, a: str, b: str, inp: RefPlanInput
) -> tuple[tuple[Action, ...], tuple[Issue, ...]]:
    """Side A gets B's version and side B gets A's, each on its own conflict branch."""
    actions: list[Action] = []
    issues: list[Issue] = []
    for side, version_owner, version in ((A, inp.name_b, b), (B, inp.name_a, a)):
        cref = conflict_ref_name(version_owner, ref)
        snapshot = inp.a if side == A else inp.b
        current = snapshot.get(cref)
        record = inp.conflicts.get((side, cref))
        if current == version:
            if record is None or record.sha != version:
                # Already in place: a no-op push just records that the program owns it.
                actions.append(UpdateRef(side, cref, current, version, conflict_source=ref))
        elif current is None:
            actions.append(UpdateRef(side, cref, None, version, conflict_source=ref))
        elif record is not None and record.sha == current:
            # Our own earlier value: the other side's branch moved (or was rebased), follow it.
            actions.append(UpdateRef(side, cref, current, version, force=True, conflict_source=ref))
        else:
            where = "A" if side == A else "B"
            issues.append(
                Issue(
                    Outcome.ATTENTION,
                    f"{where} 端的冲突分支 {cref} 已被手动修改或不是程序创建的，未更新",
                )
            )
    return tuple(actions), tuple(issues)


def _clean_up_conflict_branches(
    ref: str, inp: RefPlanInput
) -> tuple[tuple[Action, ...], tuple[Issue, ...]]:
    """The branch is no longer in conflict: remove the conflict branches the program made."""
    actions: list[Action] = []
    issues: list[Issue] = []
    for (side, cref), record in sorted(inp.conflicts.items()):
        if record.source_ref != ref:
            continue
        current = (inp.a if side == A else inp.b).get(cref)
        if current is None:
            actions.append(ForgetConflict(side, cref))
        elif current == record.sha:
            actions.append(DeleteRef(side, cref, record.sha, conflict_source=ref))
        else:
            where = "A" if side == A else "B"
            issues.append(
                Issue(
                    Outcome.ATTENTION,
                    f"{where} 端的冲突分支 {cref} 已被手动修改，冲突已解决但保留了它，"
                    "请确认后手动删除",
                )
            )
    return tuple(actions), tuple(issues)


def apply_to_snapshots(
    plans: Iterable[RefPlan], a: Mapping[str, str], b: Mapping[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    """Copies of the snapshots with every ref action of the plans applied (tests, dry runs)."""
    snaps = {A: dict(a), B: dict(b)}
    for plan in plans:
        for action in (*plan.actions, *plan.housekeeping):
            if isinstance(action, UpdateRef):
                snaps[action.side][action.ref] = action.new
            elif isinstance(action, DeleteRef):
                snaps[action.side].pop(action.ref, None)
    return snaps[A], snaps[B]
