"""Project-level planning: pairing, creation rights, pausing, skipping (dev-plan 2.5/2.6)."""

import pytest

from airtap_sync.core.config import ProjectsConfig
from airtap_sync.core.events import Outcome
from airtap_sync.gitsync.project_planner import (
    ProjectDecision,
    ProjectPlanItem,
    ProjectView,
    SideProjects,
    plan_projects,
)
from airtap_sync.gitsync.state import ProjectPair

D = ProjectDecision
ALL = ProjectsConfig()


def pv(pid: int, path: str, *, writable=True, archived=False, personal=False, default="main"):
    namespace = path.rpartition("/")[0]
    return ProjectView(pid, path, namespace, default, archived, personal, writable)


def side(
    name: str,
    projects=(),
    *,
    groups=(),
    maintainer=(),
    admin=False,
    can_create_group=True,
    username="sync",
) -> SideProjects:
    return SideProjects(
        name=name,
        projects={p.id: p for p in projects},
        groups=frozenset(g.lower() for g in groups),
        maintainer_groups=frozenset(g.lower() for g in maintainer),
        is_admin=admin,
        can_create_group=can_create_group,
        username=username,
    )


def pair(a_id=1, b_id=11, a_path="g/p", b_path="g/p", a_branch="main", b_branch="main", **kw):
    return ProjectPair(
        id=kw.get("id", 1),
        a_id=a_id,
        b_id=b_id,
        a_path=a_path,
        b_path=b_path,
        a_default_branch=a_branch,
        b_default_branch=b_branch,
        state="paused" if kw.get("paused") else "active",
        paused_reason="x" if kw.get("paused") else None,
    )


def plan(a: SideProjects, b: SideProjects, pairs=(), scope=ALL) -> list[ProjectPlanItem]:
    return plan_projects(a, b, list(pairs), scope)


def only(items: list[ProjectPlanItem]) -> ProjectPlanItem:
    assert len(items) == 1, items
    return items[0]


def outcomes(item: ProjectPlanItem) -> list[Outcome]:
    return [i.outcome for i in item.issues]


# -- known pairs --------------------------------------------------------------------


def test_healthy_pair_is_synced_quietly() -> None:
    item = only(plan(side("office", [pv(1, "g/p")]), side("lab", [pv(11, "g/p")]), [pair()]))
    assert item.decision is D.SYNC and item.pair_id == 1
    assert item.issues == () and not item.update_observed and not item.resume


def test_pairs_follow_ids_not_paths() -> None:
    # A renamed the project: still the same pair, reported once
    a = side("office", [pv(1, "g/renamed")])
    b = side("lab", [pv(11, "g/p")])
    item = only(plan(a, b, [pair()]))
    assert item.decision is D.SYNC and item.update_observed
    assert outcomes(item) == [Outcome.ATTENTION]
    assert "g/renamed" in item.issues[0].text and "g/p" in item.issues[0].text


def test_rename_on_both_sides_to_the_same_path_is_not_a_problem() -> None:
    a, b = side("office", [pv(1, "h/p")]), side("lab", [pv(11, "H/P")])
    item = only(plan(a, b, [pair()]))
    assert item.decision is D.SYNC and item.update_observed and item.issues == ()


def test_unchanged_mismatch_is_not_reported_again() -> None:
    a, b = side("office", [pv(1, "g/renamed")]), side("lab", [pv(11, "g/p")])
    known = pair(a_path="g/renamed", b_path="g/p")
    item = only(plan(a, b, [known]))
    assert item.issues == () and not item.update_observed


def test_default_branch_change_is_reported_once_and_remembered() -> None:
    a, b = side("office", [pv(1, "g/p", default="dev")]), side("lab", [pv(11, "g/p")])
    item = only(plan(a, b, [pair()]))
    assert item.update_observed and outcomes(item) == [Outcome.ATTENTION]
    assert (
        "office" in item.issues[0].text
        and "main" in item.issues[0].text
        and "dev" in item.issues[0].text
    )


def test_unknown_stored_default_branch_is_learned_silently() -> None:
    a, b = side("office", [pv(1, "g/p")]), side("lab", [pv(11, "g/p")])
    item = only(plan(a, b, [pair(a_branch=None, b_branch=None)]))
    assert item.update_observed and item.issues == ()


def test_deleted_on_one_side_pauses_and_reports() -> None:
    a, b = side("office", []), side("lab", [pv(11, "g/p")])
    item = only(plan(a, b, [pair()]))
    assert item.decision is D.PAUSE and outcomes(item) == [Outcome.ATTENTION]
    assert "office" in item.issues[0].text and "暂停" in item.issues[0].text
    assert item.a is None and item.b is not None


def test_still_paused_is_only_informational() -> None:
    a, b = side("office", [pv(1, "g/p")]), side("lab", [])
    item = only(plan(a, b, [pair(paused=True)]))
    assert item.decision is D.PAUSED and outcomes(item) == [Outcome.SKIPPED]


def test_both_sides_gone_removes_the_pair() -> None:
    item = only(plan(side("office"), side("lab"), [pair(paused=True)]))
    assert item.decision is D.REMOVE_PAIR and item.issues == ()


def test_paused_pair_resumes_when_both_sides_are_back() -> None:
    a, b = side("office", [pv(1, "g/p")]), side("lab", [pv(11, "g/p")])
    item = only(plan(a, b, [pair(paused=True)]))
    assert item.decision is D.SYNC and item.resume


@pytest.mark.parametrize(
    ("va", "vb", "decision", "where"),
    [
        (dict(archived=True), {}, D.SKIP_ARCHIVED, "office"),
        ({}, dict(archived=True), D.SKIP_ARCHIVED, "lab"),
        (dict(writable=False), {}, D.SKIP_NO_ACCESS, "office"),
        ({}, dict(writable=False), D.SKIP_NO_ACCESS, "lab"),
        (dict(archived=True, writable=False), {}, D.SKIP_ARCHIVED, "office"),
    ],
)
def test_archived_or_read_only_pairs_are_skipped_informationally(va, vb, decision, where) -> None:
    a, b = side("office", [pv(1, "g/p", **va)]), side("lab", [pv(11, "g/p", **vb)])
    item = only(plan(a, b, [pair()]))
    assert item.decision is decision
    assert outcomes(item) == [
        Outcome.SKIPPED
    ]  # steady state, must not turn every run's exit code on
    assert where in item.issues[0].text


def test_pairs_outside_the_scope_are_ignored_but_still_cleaned_up() -> None:
    scope = ProjectsConfig(include=("*",), exclude=("g/*",))
    a, b = side("office", [pv(1, "g/p")]), side("lab", [pv(11, "g/p")])
    assert plan(a, b, [pair()], scope) == []
    assert only(plan(side("office"), side("lab"), [pair()], scope)).decision is D.REMOVE_PAIR


def test_scope_must_match_both_paths_of_a_pair() -> None:
    scope = ProjectsConfig(include=("*",), exclude=("old/*",))
    a, b = side("office", [pv(1, "old/p")]), side("lab", [pv(11, "g/p")])
    assert plan(a, b, [pair()], scope) == []


# -- unpaired projects: pairing by path -----------------------------------------------


def test_same_path_on_both_sides_is_paired_case_insensitively() -> None:
    a, b = side("office", [pv(1, "Team/App")]), side("lab", [pv(11, "team/app")])
    item = only(plan(a, b))
    assert item.decision is D.PAIR and item.pair_id is None
    assert item.a is not None and item.b is not None and (item.a.id, item.b.id) == (1, 11)


def test_pairing_is_skipped_for_archived_and_read_only_pairs() -> None:
    a = side("office", [pv(1, "g/arch", archived=True), pv(2, "g/ro", writable=False)])
    b = side("lab", [pv(11, "g/arch"), pv(12, "g/ro")])
    decisions = {i.path: i.decision for i in plan(a, b)}
    assert decisions == {"g/arch": D.SKIP_ARCHIVED, "g/ro": D.SKIP_NO_ACCESS}


def test_projects_nobody_can_write_to_are_ignored() -> None:
    a = side("office", [pv(1, "pub/p", writable=False)])
    b = side("lab", [pv(11, "pub/p", writable=False)])
    assert plan(a, b) == []


def test_only_unpaired_projects_are_matched_by_path() -> None:
    a = side("office", [pv(1, "g/p"), pv(2, "g/new")])
    b = side("lab", [pv(11, "g/p"), pv(12, "g/new")])
    items = plan(a, b, [pair()])
    assert {i.path: i.decision for i in items} == {"g/p": D.SYNC, "g/new": D.PAIR}


# -- unpaired projects: creating the counterpart ---------------------------------------


def create_case(src_path="team/sub/p", **target):
    a = side("office", [pv(1, src_path)])
    b = side("lab", [], **target)
    return only(plan(a, b))


def test_project_in_an_existing_group_where_we_are_maintainer() -> None:
    item = create_case("team/p", groups=["team"], maintainer=["team"])
    assert item.decision is D.CREATE and item.issues == ()
    spec = item.create
    assert spec is not None and spec.target == "b" and spec.namespace == "team"
    assert spec.missing_groups == () and spec.source.id == 1


def test_missing_subgroups_are_created_outermost_first() -> None:
    item = create_case("team/sub/deep/p", groups=["team"], maintainer=["team"])
    assert item.decision is D.CREATE and item.create is not None
    assert item.create.missing_groups == ("team/sub", "team/sub/deep")


def test_missing_top_level_group_needs_permission_to_create_groups() -> None:
    ok = create_case("team/sub/p", can_create_group=True)
    assert ok.decision is D.CREATE and ok.create is not None
    assert ok.create.missing_groups == ("team", "team/sub")
    no = create_case("team/sub/p", can_create_group=False)
    assert no.decision is D.CANNOT_CREATE and outcomes(no) == [Outcome.ATTENTION]
    assert "顶层群组" in no.issues[0].text and no.create is None


def test_developer_role_is_not_enough_for_an_existing_namespace() -> None:
    item = create_case("team/p", groups=["team"], maintainer=[])
    assert item.decision is D.CANNOT_CREATE
    assert "Maintainer" in item.issues[0].text and "team" in item.issues[0].text


def test_developer_role_is_not_enough_to_create_a_subgroup() -> None:
    item = create_case("team/sub/p", groups=["team"], maintainer=[])
    assert item.decision is D.CANNOT_CREATE and "子群组" in item.issues[0].text


def test_inherited_maintainer_role_counts_for_nested_namespaces() -> None:
    item = create_case("team/sub/p", groups=["team", "team/sub"], maintainer=["team/sub"])
    assert item.decision is D.CREATE


def test_group_lookup_is_case_insensitive() -> None:
    item = create_case("Team/p", groups=["TEAM"], maintainer=["team"])
    assert item.decision is D.CREATE and item.create is not None
    assert item.create.missing_groups == ()


def test_admin_may_create_anything() -> None:
    item = create_case("team/sub/p", admin=True, can_create_group=False)
    assert item.decision is D.CREATE and item.create is not None
    assert item.create.missing_groups == ("team", "team/sub")


def test_project_that_exists_only_on_b_is_created_on_a() -> None:
    a = side("office", [], groups=["g"], maintainer=["g"])
    b = side("lab", [pv(11, "g/p")])
    item = only(plan(a, b))
    assert item.decision is D.CREATE and item.create is not None and item.create.target == "a"
    assert item.a is None and item.b is not None


def test_empty_projects_are_created_like_any_other() -> None:
    a = side("office", [pv(1, "g/empty", default=None)])
    b = side("lab", [], groups=["g"], maintainer=["g"])
    assert only(plan(a, b)).decision is D.CREATE


def test_archived_source_is_not_copied() -> None:
    a = side("office", [pv(1, "g/old", archived=True)])
    item = only(plan(a, side("lab", [], groups=["g"], maintainer=["g"])))
    assert item.decision is D.SKIP_ARCHIVED and outcomes(item) == [Outcome.SKIPPED]


def test_visible_but_read_only_projects_are_not_mirrored() -> None:
    a = side("office", [pv(1, "pub/p", writable=False)])
    assert plan(a, side("lab", [])) == []


def test_personal_namespace_rules() -> None:
    own = pv(1, "sync/mine", personal=True)
    foreign = pv(2, "alice/p", personal=True)
    a = side("office", [own, foreign])
    items = {i.path: i for i in plan(a, side("lab", [], username="sync"))}
    assert items["sync/mine"].decision is D.CREATE
    assert items["sync/mine"].create is not None and items["sync/mine"].create.missing_groups == ()
    assert items["alice/p"].decision is D.CANNOT_CREATE
    assert (
        outcomes(items["alice/p"]) == [Outcome.ATTENTION]
        and "alice" in items["alice/p"].issues[0].text
    )
    admin = {i.path: i.decision for i in plan(a, side("lab", [], admin=True))}
    assert admin == {"sync/mine": D.CREATE, "alice/p": D.CREATE}


def test_path_taken_by_a_paired_project_blocks_creation() -> None:
    # g/p on A (id 2) is new, but g/p on B (id 11) belongs to the pair with A's renamed id 1
    a = side("office", [pv(1, "g/renamed"), pv(2, "g/p")], groups=["g"], maintainer=["g"])
    b = side("lab", [pv(11, "g/p")], groups=["g"], maintainer=["g"])
    items = {i.path: i for i in plan(a, b, [pair(a_path="g/p")])}
    assert (
        items["g/p"].decision is D.CANNOT_CREATE
        and "已与别的工程配对" in items["g/p"].issues[0].text
    )
    assert items["g/renamed"].decision is D.SYNC


def test_include_and_exclude_apply_to_unpaired_projects() -> None:
    scope = ProjectsConfig(include=("team/*",), exclude=("team/sandbox/*",))
    a = side("office", [pv(1, "team/p"), pv(2, "team/sandbox/x"), pv(3, "other/y")])
    b = side("lab", [], groups=["team"], maintainer=["team"])
    assert [i.path for i in plan(a, b, scope=scope)] == ["team/p"]


def test_items_are_ordered_by_path_and_planning_is_deterministic() -> None:
    a = side(
        "office", [pv(3, "z/p"), pv(1, "a/p"), pv(2, "M/p")], groups=["z", "a", "m"], maintainer=[]
    )
    b = side("lab", [pv(13, "z/p")])
    first = plan(a, b)
    assert [i.path for i in first] == ["a/p", "M/p", "z/p"]
    assert plan(a, b) == first
