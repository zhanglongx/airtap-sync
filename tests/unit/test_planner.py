"""Table-driven tests of the ref planner (docs/dev-plan.md 2.2-2.4) plus exhaustive invariants."""

from itertools import product
from types import MappingProxyType

import pytest

from airtap_sync.core.events import Outcome
from airtap_sync.gitsync.actions import (
    A,
    B,
    Decision,
    DeleteRef,
    ForgetConflict,
    RefPlan,
    UpdateRef,
)
from airtap_sync.gitsync.planner import (
    ConflictRecord,
    RefPlanInput,
    apply_to_snapshots,
    conflict_ref_name,
    is_regular_ref,
    plan_refs,
)

# A tiny history:  c1 <- c2 <- c3   and   c1 <- d <- e   (d, e diverge from c2, c3)
PARENT = {"c1": None, "c2": "c1", "c3": "c2", "d": "c1", "e": "d"}
COMMITS = list(PARENT)


def ancestors(sha: str) -> set[str]:
    found = set()
    while sha is not None:
        found.add(sha)
        sha = PARENT[sha]
    return found


def is_ancestor(old: str, new: str) -> bool:
    return old in ancestors(new)


def never(old: str, new: str) -> bool:
    raise AssertionError("ancestry must not be consulted")


FF, RESTORE = Decision.FAST_FORWARD, Decision.RESTORE
MAIN = "refs/heads/main"
FEAT = "refs/heads/feature/x"
CONF_A = "refs/heads/airtap/conflict/lab/main"  # lives on A, holds B's version
CONF_B = "refs/heads/airtap/conflict/office/main"  # lives on B, holds A's version


def U(side: str, old: str | None, new: str, ref: str = MAIN) -> tuple[UpdateRef]:
    return (UpdateRef(side, ref, old, new),)


def D(side: str, expected: str, ref: str = MAIN) -> tuple[DeleteRef]:
    return (DeleteRef(side, ref, expected),)


def make(base=None, a=None, b=None, conflicts=None) -> RefPlanInput:
    return RefPlanInput("office", "lab", base or {}, a or {}, b or {}, conflicts or {})


def plan_one(ref: str, inp: RefPlanInput, ancestry=is_ancestor) -> RefPlan:
    plans = plan_refs(inp, ancestry)
    assert [p.ref for p in plans] == [ref]
    return plans[0]


def branch_inputs(base, a, b) -> RefPlanInput:
    def snap(v):
        return {} if v is None else {MAIN: v}

    return make(snap(base), snap(a), snap(b))


# -- branches: base / A / B -----------------------------------------------------

BRANCH_CASES = [
    # id, base, a, b, decision, actions, base_op, base_sha
    ("in sync, nothing to record", "c1", "c1", "c1", None, (), "keep", None),
    ("in sync, base is stale", "c1", "c2", "c2", Decision.SYNCED, (), "set", "c2"),
    ("in sync, no base", None, "c1", "c1", Decision.SYNCED, (), "set", "c1"),
    ("deleted on both sides", "c1", None, None, Decision.GONE, (), "clear", None),
    ("not there at all", None, None, None, None, (), "keep", None),
    ("new on B", None, None, "c1", Decision.CREATE, U(A, None, "c1"), "set", "c1"),
    ("new on A", None, "c1", None, Decision.CREATE, U(B, None, "c1"), "set", "c1"),
    ("B advanced", "c1", "c1", "c2", FF, U(A, "c1", "c2"), "set", "c2"),
    ("A advanced", "c1", "c2", "c1", FF, U(B, "c1", "c2"), "set", "c2"),
    ("B advanced by several commits", "c1", "c1", "c3", FF, U(A, "c1", "c3"), "set", "c3"),
    ("B rewritten", "c2", "c2", "d", Decision.CONFLICT, (), "keep", None),
    ("B reset backwards, A untouched", "c2", "c2", "c1", Decision.CONFLICT, (), "keep", None),
    ("A reset backwards, B untouched", "c2", "c1", "c2", Decision.CONFLICT, (), "keep", None),
    ("both moved, A behind", "c1", "c2", "c3", FF, U(A, "c2", "c3"), "set", "c3"),
    ("both moved, B behind", "c1", "c3", "c2", FF, U(B, "c2", "c3"), "set", "c3"),
    ("both moved, diverged", "c1", "c2", "d", Decision.CONFLICT, (), "keep", None),
    ("no base, A behind", None, "c1", "c2", FF, U(A, "c1", "c2"), "set", "c2"),
    ("no base, B behind", None, "c3", "c1", FF, U(B, "c1", "c3"), "set", "c3"),
    ("no base, diverged", None, "c2", "d", Decision.CONFLICT, (), "keep", None),
    ("deleted on B, A unchanged", "c1", "c1", None, Decision.DELETE, D(A, "c1"), "clear", None),
    ("deleted on A, B unchanged", "c1", None, "c1", Decision.DELETE, D(B, "c1"), "clear", None),
    ("deleted on B, A modified", "c1", "c2", None, RESTORE, U(B, None, "c2"), "set", "c2"),
    ("deleted on A, B modified", "c1", None, "c2", RESTORE, U(A, None, "c2"), "set", "c2"),
]  # fmt: skip


@pytest.mark.parametrize(
    ("base", "a", "b", "decision", "actions", "base_op", "base_sha"),
    [c[1:] for c in BRANCH_CASES],
    ids=[c[0] for c in BRANCH_CASES],
)
def test_branch_decisions(base, a, b, decision, actions, base_op, base_sha) -> None:
    plans = plan_refs(branch_inputs(base, a, b), is_ancestor)
    if decision is None:
        assert plans == []
        return
    (plan,) = plans
    assert plan.ref == MAIN
    assert plan.decision is decision
    assert plan.actions == actions
    assert (plan.base_op, plan.base_sha) == (base_op, base_sha)


def test_restore_is_flagged_for_attention() -> None:
    plan = plan_one(MAIN, branch_inputs("c1", "c2", None))
    assert [i.outcome for i in plan.issues] == [Outcome.ATTENTION]
    assert "修改优先" in plan.issues[0].text


def test_ancestry_is_only_asked_when_needed() -> None:
    for base, a, b in [
        ("c1", "c1", "c1"),
        (None, "c1", None),
        ("c1", "c1", None),
        ("c1", None, "c2"),
    ]:
        plan_refs(branch_inputs(base, a, b), never)  # raises if consulted


def test_each_ref_is_planned_independently_and_in_order() -> None:
    inp = make(
        base={MAIN: "c1", FEAT: "c1"},
        a={MAIN: "c1", FEAT: "c2", "refs/heads/new": "c1"},
        b={MAIN: "c2", FEAT: "c1", "refs/heads/new2": "c1"},
    )
    plans = plan_refs(inp, is_ancestor)
    assert [(p.ref, p.decision) for p in plans] == [
        ("refs/heads/feature/x", Decision.FAST_FORWARD),
        ("refs/heads/main", Decision.FAST_FORWARD),
        ("refs/heads/new", Decision.CREATE),
        ("refs/heads/new2", Decision.CREATE),
    ]
    assert plans[0].actions == (UpdateRef(B, FEAT, "c1", "c2"),)
    assert plans[1].actions == U(A, "c1", "c2")


def test_only_branches_and_tags_are_regular_refs() -> None:
    assert is_regular_ref("refs/heads/main") and is_regular_ref("refs/tags/v1")
    assert not is_regular_ref("refs/heads/airtap/conflict/lab/main")
    assert not is_regular_ref("refs/heads/airtap/anything")
    assert not is_regular_ref("refs/merge-requests/1/head") and not is_regular_ref("HEAD")
    assert is_regular_ref("refs/heads/airtap")  # a branch merely named like the namespace


def test_program_namespace_and_foreign_refs_are_ignored() -> None:
    inp = make(
        a={
            CONF_A: "c1",
            "refs/heads/airtap/x": "c2",
            "refs/merge-requests/1/head": "c1",
            "HEAD": "c1",
        },
        b={CONF_B: "c3"},
    )
    assert plan_refs(inp, is_ancestor) == []


# -- tags -------------------------------------------------------------------------

V1 = "refs/tags/v1"
TAG_CASES = [
    ("new on A", None, "t1", None, Decision.CREATE, U(B, None, "t1", V1), "set", "t1"),
    ("new on B", None, None, "t1", Decision.CREATE, U(A, None, "t1", V1), "set", "t1"),
    ("same on both, no base", None, "t1", "t1", Decision.SYNCED, (), "set", "t1"),
    ("same on both, recorded", "t1", "t1", "t1", None, (), "keep", None),
    ("deleted on B", "t1", "t1", None, Decision.DELETE, D(A, "t1", V1), "clear", None),
    ("deleted on A", "t1", None, "t1", Decision.DELETE, D(B, "t1", V1), "clear", None),
    ("deleted on both", "t1", None, None, Decision.GONE, (), "clear", None),
    ("deleted on B but moved on A", "t1", "t2", None, RESTORE, U(B, None, "t2", V1), "set", "t2"),
    ("different objects, no base", None, "t1", "t2", Decision.TAG_CONFLICT, (), "keep", None),
    ("different objects, A unchanged", "t1", "t1", "t2", Decision.TAG_CONFLICT, (), "keep", None),
    ("different objects, B unchanged", "t1", "t2", "t1", Decision.TAG_CONFLICT, (), "keep", None),
    ("different objects, both moved", "t0", "t1", "t2", Decision.TAG_CONFLICT, (), "keep", None),
]  # fmt: skip


@pytest.mark.parametrize(
    ("base", "a", "b", "decision", "actions", "base_op", "base_sha"),
    [c[1:] for c in TAG_CASES],
    ids=[c[0] for c in TAG_CASES],
)
def test_tag_decisions(base, a, b, decision, actions, base_op, base_sha) -> None:
    def snap(v):
        return {} if v is None else {V1: v}

    plans = plan_refs(make(snap(base), snap(a), snap(b)), never)  # tags never use ancestry
    if decision is None:
        assert plans == []
        return
    (plan,) = plans
    assert (plan.decision, plan.actions, plan.base_op, plan.base_sha) == (
        decision,
        actions,
        base_op,
        base_sha,
    )
    if decision is Decision.TAG_CONFLICT:
        assert [i.outcome for i in plan.issues] == [Outcome.CONFLICT]
        assert not plan.housekeeping  # no conflict branches for tags


# -- conflict branches --------------------------------------------------------------

DIVERGED = dict(base={MAIN: "c1"}, a={MAIN: "c2"}, b={MAIN: "d"})


def test_conflict_pushes_each_sides_version_to_the_other_side() -> None:
    plan = plan_one(MAIN, make(**DIVERGED))
    assert plan.decision is Decision.CONFLICT
    assert plan.actions == () and plan.base_op == "keep"  # branches and base stay as they are
    assert plan.housekeeping == (
        UpdateRef(A, CONF_A, None, "d", conflict_source=MAIN),  # A receives B's version
        UpdateRef(B, CONF_B, None, "c2", conflict_source=MAIN),  # B receives A's version
    )
    assert [i.outcome for i in plan.issues] == [Outcome.CONFLICT]


def test_conflict_branch_names_follow_the_side_names() -> None:
    assert conflict_ref_name("lab", MAIN) == CONF_A
    assert conflict_ref_name("lab", FEAT) == "refs/heads/airtap/conflict/lab/feature/x"


def test_conflict_that_is_already_in_place_only_reports() -> None:
    inp = make(
        **DIVERGED,
        conflicts={
            (A, CONF_A): ConflictRecord(MAIN, "d"),
            (B, CONF_B): ConflictRecord(MAIN, "c2"),
        },
    )
    inp = RefPlanInput(
        "office", "lab", inp.base, {**inp.a, CONF_A: "d"}, {**inp.b, CONF_B: "c2"}, inp.conflicts
    )
    plan = plan_one(MAIN, inp)
    assert plan.decision is Decision.CONFLICT and plan.housekeeping == ()
    assert [i.outcome for i in plan.issues] == [Outcome.CONFLICT]  # still needs a human


def test_existing_conflict_branch_without_a_record_is_adopted_by_a_noop_push() -> None:
    inp = RefPlanInput("office", "lab", {MAIN: "c1"}, {MAIN: "c2", CONF_A: "d"}, {MAIN: "d"}, {})
    plan = plan_one(MAIN, inp)
    assert UpdateRef(A, CONF_A, "d", "d", conflict_source=MAIN) in plan.housekeeping


def test_conflict_branch_follows_a_rebase_of_the_other_side() -> None:
    inp = RefPlanInput(
        "office",
        "lab",
        {MAIN: "c1"},
        {MAIN: "c2", CONF_A: "d"},  # A holds the old B version "d"
        {MAIN: "e"},  # B was rebuilt: now "e"
        {(A, CONF_A): ConflictRecord(MAIN, "d")},
    )
    plan = plan_one(MAIN, inp)
    assert UpdateRef(A, CONF_A, "d", "e", force=True, conflict_source=MAIN) in plan.housekeeping


def test_hand_edited_conflict_branch_is_left_alone_and_reported() -> None:
    inp = RefPlanInput(
        "office",
        "lab",
        {MAIN: "c1"},
        {MAIN: "c2", CONF_A: "c3"},  # somebody pushed to the conflict branch
        {MAIN: "d"},
        {(A, CONF_A): ConflictRecord(MAIN, "d")},
    )
    plan = plan_one(MAIN, inp)
    assert [a.side for a in plan.housekeeping] == [B]  # B's conflict branch is still created
    assert [i.outcome for i in plan.issues] == [Outcome.CONFLICT, Outcome.ATTENTION]
    assert "已被手动修改" in plan.issues[1].text


def test_conflict_branch_not_made_by_the_program_is_not_touched() -> None:
    inp = RefPlanInput("office", "lab", {MAIN: "c1"}, {MAIN: "c2", CONF_A: "c3"}, {MAIN: "d"}, {})
    plan = plan_one(MAIN, inp)
    assert all(a.side == B for a in plan.housekeeping)
    assert plan.issues[-1].outcome is Outcome.ATTENTION


def both_records(sha_a: str = "d", sha_b: str = "c2") -> dict:
    return {(A, CONF_A): ConflictRecord(MAIN, sha_a), (B, CONF_B): ConflictRecord(MAIN, sha_b)}


def with_conflict_branches(base, a, b, *, conf_a="d", conf_b="c2", records=None) -> RefPlanInput:
    a = {**a, **({CONF_A: conf_a} if conf_a else {})}
    b = {**b, **({CONF_B: conf_b} if conf_b else {})}
    return RefPlanInput("office", "lab", base, a, b, both_records() if records is None else records)


def test_resolution_fast_forwards_first_then_removes_conflict_branches() -> None:
    # a human merged the conflict branch on B: B is now ahead of A
    inp = with_conflict_branches({MAIN: "c1"}, {MAIN: "c2"}, {MAIN: "m"})
    parent = dict(PARENT, m="c2")
    plan = plan_one(MAIN, inp, ancestry=lambda old, new: old in _anc(parent, new))
    assert plan.decision is Decision.FAST_FORWARD
    assert plan.actions == U(A, "c2", "m")
    assert plan.housekeeping == (
        DeleteRef(A, CONF_A, "d", conflict_source=MAIN),
        DeleteRef(B, CONF_B, "c2", conflict_source=MAIN),
    )
    assert (plan.base_op, plan.base_sha) == ("set", "m")


def _anc(parent: dict, sha: str) -> set[str]:
    out = set()
    while sha is not None:
        out.add(sha)
        sha = parent[sha]
    return out


def test_resolution_by_making_both_sides_equal() -> None:
    inp = with_conflict_branches({MAIN: "c1"}, {MAIN: "c3"}, {MAIN: "c3"})
    plan = plan_one(MAIN, inp)
    assert plan.decision is Decision.SYNCED and plan.base_sha == "c3"
    assert [type(a) for a in plan.housekeeping] == [DeleteRef, DeleteRef]


def test_cleanup_when_nothing_else_changed() -> None:
    inp = with_conflict_branches({MAIN: "c3"}, {MAIN: "c3"}, {MAIN: "c3"})
    plan = plan_one(MAIN, inp)
    assert plan.decision is Decision.CLEANUP
    assert plan.actions == () and plan.base_op == "keep" and len(plan.housekeeping) == 2


def test_cleanup_when_the_branch_is_gone_everywhere() -> None:
    inp = with_conflict_branches({MAIN: "c1"}, {}, {})
    plan = plan_one(MAIN, inp)
    assert plan.decision is Decision.GONE and plan.base_op == "clear"
    assert len(plan.housekeeping) == 2


def test_cleanup_when_the_branch_was_never_known_but_records_remain() -> None:
    plan = plan_one(MAIN, with_conflict_branches({}, {}, {}))
    assert plan.decision is Decision.CLEANUP


def test_cleanup_forgets_records_of_branches_that_are_already_gone() -> None:
    inp = with_conflict_branches({MAIN: "c3"}, {MAIN: "c3"}, {MAIN: "c3"}, conf_a=None, conf_b="c2")
    plan = plan_one(MAIN, inp)
    assert plan.housekeeping == (
        ForgetConflict(A, CONF_A),
        DeleteRef(B, CONF_B, "c2", conflict_source=MAIN),
    )


def test_cleanup_keeps_a_hand_edited_conflict_branch_and_reports() -> None:
    inp = with_conflict_branches({MAIN: "c3"}, {MAIN: "c3"}, {MAIN: "c3"}, conf_a="c1")
    plan = plan_one(MAIN, inp)
    assert plan.housekeeping == (DeleteRef(B, CONF_B, "c2", conflict_source=MAIN),)
    assert [i.outcome for i in plan.issues] == [Outcome.ATTENTION]


def test_records_of_other_branches_are_not_touched() -> None:
    other = "refs/heads/other"
    both = {MAIN: "c1", other: "c1"}
    record = ConflictRecord(other, "d")
    inp = RefPlanInput(
        "office", "lab", both, both, both, {(A, "refs/heads/airtap/conflict/lab/other"): record}
    )
    plan = plan_one(other, inp)
    assert plan.decision is Decision.CLEANUP


# -- exhaustive invariants ------------------------------------------------------------

UNIVERSE = [None, *COMMITS]


def _simulate(inp: RefPlanInput, plans: list[RefPlan]) -> RefPlanInput:
    """The world after the plans were executed successfully."""
    a, b = apply_to_snapshots(plans, inp.a, inp.b)
    base = dict(inp.base)
    records = dict(inp.conflicts)
    for p in plans:
        if p.base_op == "set":
            assert p.base_sha is not None
            base[p.ref] = p.base_sha
        elif p.base_op == "clear":
            base.pop(p.ref, None)
        for act in (*p.actions, *p.housekeeping):
            if isinstance(act, UpdateRef) and act.conflict_source:
                records[(act.side, act.ref)] = ConflictRecord(act.conflict_source, act.new)
            elif isinstance(act, DeleteRef | ForgetConflict) and (act.side, act.ref) in records:
                del records[(act.side, act.ref)]
    return RefPlanInput(inp.name_a, inp.name_b, base, a, b, records)


@pytest.mark.parametrize("kind", ["branch", "tag"])
def test_invariants_over_every_combination(kind: str) -> None:
    ref = MAIN if kind == "branch" else V1
    ancestry = is_ancestor if kind == "branch" else never
    for base, a, b in product(UNIVERSE, repeat=3):

        def snap(v):
            return {} if v is None else {ref: v}

        inp = make(snap(base), snap(a), snap(b))
        label = f"base={base} a={a} b={b}"
        plans = plan_refs(inp, ancestry)
        assert len(plans) <= 1, label
        for p in plans:
            snaps = {A: inp.a.get(ref), B: inp.b.get(ref)}
            for act in p.actions:
                # every action is a compare-and-swap on what the planner saw
                if isinstance(act, UpdateRef):
                    assert act.old == snaps[act.side], label
                    assert not act.force and act.conflict_source is None, label
                    if kind == "branch" and act.old is not None:
                        assert act.old != act.new and is_ancestor(act.old, act.new), label
                else:
                    assert isinstance(act, DeleteRef), label
                    # a deletion only ever removes a value that has not changed since the base
                    assert act.expected == snaps[act.side] == inp.base.get(ref), label
            assert kind == "branch" or not p.housekeeping, label

        # Once executed, the world is stable: a second run has nothing left to do ...
        after = _simulate(inp, plans)
        again = plan_refs(after, ancestry)
        stuck = {Decision.CONFLICT, Decision.TAG_CONFLICT}
        assert all(p.decision in stuck and not p.actions and not p.housekeeping for p in again), (
            label
        )
        # ... and either the two sides agree on the ref or a human has to decide.
        va, vb = after.a.get(ref), after.b.get(ref)
        if not any(p.decision in stuck for p in plans):
            assert va == vb, label
            assert after.base.get(ref) == va, label


def test_plans_are_deterministic_and_do_not_mutate_inputs() -> None:
    base, a, b = {MAIN: "c1"}, {MAIN: "c2", CONF_A: "d"}, {MAIN: "d"}
    snapshot = (dict(base), dict(a), dict(b))
    inp = RefPlanInput("office", "lab", base, a, b, {(A, CONF_A): ConflictRecord(MAIN, "d")})
    first = plan_refs(inp, is_ancestor)
    assert plan_refs(inp, is_ancestor) == first
    assert (base, a, b) == snapshot


def test_inputs_may_be_any_mapping() -> None:
    inp = RefPlanInput(
        "office",
        "lab",
        MappingProxyType({MAIN: "c1"}),
        MappingProxyType({MAIN: "c1"}),
        MappingProxyType({MAIN: "c2"}),
    )
    assert plan_one(MAIN, inp).decision is Decision.FAST_FORWARD
