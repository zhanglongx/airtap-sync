"""Project-level planner: which projects to pair, create, pause, skip or sync (dev-plan 2.5/2.6).

Like the ref planner this is a pure function over snapshots: the two sides' project and group
lists (as seen by the sync account) and the pairs recorded in the state database.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from airtap_sync.core.config import ProjectsConfig
from airtap_sync.core.events import Outcome
from airtap_sync.gitsync.actions import A, B, Issue
from airtap_sync.gitsync.state import ProjectPair


@dataclass(frozen=True, slots=True)
class ProjectView:
    """A project as one side's GitLab reports it."""

    id: int
    path: str  # path_with_namespace
    namespace: str  # full path of the group, or the user name for a personal namespace
    default_branch: str | None
    archived: bool
    personal: bool  # lives in a personal (user) namespace
    writable: bool  # the sync account can push (server-side min_access_level filter)


@dataclass(frozen=True, slots=True)
class SideProjects:
    """What the sync account can see and do on one side."""

    name: str
    projects: Mapping[int, ProjectView]  # every visible project by id
    groups: frozenset[str]  # lower-cased full paths of the visible groups
    maintainer_groups: frozenset[str]  # lower-cased full paths where the role is >= Maintainer
    is_admin: bool
    can_create_group: bool  # may create top-level groups
    username: str  # owner of the account's own personal namespace


class ProjectDecision(StrEnum):
    SYNC = "sync"  # both sides present and usable: plan the refs
    PAIR = "pair"  # same path on both sides, not paired yet: record the pair, then sync
    CREATE = "create"  # exists on one side only: create it on the other and push everything
    CANNOT_CREATE = "cannot-create"  # would be created, but the account may not / cannot
    PAUSE = "pause"  # one side of a known pair disappeared: stop syncing it, report once
    PAUSED = "paused"  # still paused
    REMOVE_PAIR = "remove-pair"  # both sides are gone: forget the pair
    SKIP_ARCHIVED = "skip-archived"
    SKIP_NO_ACCESS = "skip-no-access"


@dataclass(frozen=True, slots=True)
class CreateSpec:
    target: str  # side ("a"/"b") that gets the new project
    source: ProjectView  # the project to copy, from the other side
    namespace: str  # full path of the namespace the project goes into
    missing_groups: tuple[str, ...]  # full paths of groups to create first, outermost first


@dataclass(frozen=True, slots=True)
class ProjectPlanItem:
    decision: ProjectDecision
    path: str  # display path
    pair_id: int | None = None
    a: ProjectView | None = None
    b: ProjectView | None = None
    create: CreateSpec | None = None
    resume: bool = False  # SYNC: the pair was paused and both sides are back
    update_observed: bool = False  # SYNC: stored paths / default branches are out of date
    issues: tuple[Issue, ...] = ()


def plan_projects(
    a: SideProjects,
    b: SideProjects,
    pairs: Sequence[ProjectPair],
    scope: ProjectsConfig,
) -> list[ProjectPlanItem]:
    """Decide what to do about every project; items are ordered by path."""
    items: list[ProjectPlanItem] = []
    for pair in pairs:
        item = _plan_pair(pair, a, b, scope)
        if item is not None:
            items.append(item)

    unpaired_a = {i: v for i, v in a.projects.items() if i not in {p.a_id for p in pairs}}
    unpaired_b = {i: v for i, v in b.projects.items() if i not in {p.b_id for p in pairs}}
    b_by_path = {v.path.lower(): v for v in unpaired_b.values()}
    for va in sorted(unpaired_a.values(), key=lambda v: v.path.lower()):
        vb = b_by_path.pop(va.path.lower(), None)
        item = (
            _plan_new_pair(va, vb, a, b, scope)
            if vb is not None
            else _plan_create(va, A, b, a, scope)
        )
        if item is not None:
            items.append(item)
    for vb in sorted(b_by_path.values(), key=lambda v: v.path.lower()):
        item = _plan_create(vb, B, a, b, scope)
        if item is not None:
            items.append(item)
    return sorted(items, key=lambda i: (i.path.lower(), i.decision))


def _plan_pair(
    pair: ProjectPair, a: SideProjects, b: SideProjects, scope: ProjectsConfig
) -> ProjectPlanItem | None:
    pa, pb = a.projects.get(pair.a_id), b.projects.get(pair.b_id)
    a_path = pa.path if pa else pair.a_path
    b_path = pb.path if pb else pair.b_path
    path = a_path
    if pa is None and pb is None:
        return ProjectPlanItem(ProjectDecision.REMOVE_PAIR, path, pair.id)
    if not (scope.matches(a_path) and scope.matches(b_path)):
        return None  # filtered out: neither synced nor reported

    if pa is None or pb is None:
        side_name, gone_id, gone_path = (
            (a.name, pair.a_id, pair.a_path) if pa is None else (b.name, pair.b_id, pair.b_path)
        )
        if pair.paused:
            text = (
                f"仍处于暂停：{side_name} 端的工程已删除或不可访问"
                f"（ID {gone_id}，原路径 {gone_path}）"
            )
            return ProjectPlanItem(
                ProjectDecision.PAUSED,
                path,
                pair.id,
                pa,
                pb,
                issues=(Issue(Outcome.SKIPPED, text),),
            )
        text = (
            f"{side_name} 端的工程已删除或同步账号已无权访问（ID {gone_id}，原路径 {gone_path}）；"
            "该工程对已暂停同步，对端不会被删除或重建"
        )
        return ProjectPlanItem(
            ProjectDecision.PAUSE, path, pair.id, pa, pb, issues=(Issue(Outcome.ATTENTION, text),)
        )

    issues, changed = _observed_changes(pair, pa, pb, a.name, b.name)
    skip = _skip_reason(pa, pb, a.name, b.name)
    if skip is not None:
        decision, text = skip
        issues = (Issue(Outcome.SKIPPED, text), *issues)
        return ProjectPlanItem(
            decision, path, pair.id, pa, pb, update_observed=changed, issues=issues
        )
    return ProjectPlanItem(
        ProjectDecision.SYNC,
        path,
        pair.id,
        pa,
        pb,
        resume=pair.paused,
        update_observed=changed,
        issues=issues,
    )


def _observed_changes(
    pair: ProjectPair, pa: ProjectView, pb: ProjectView, name_a: str, name_b: str
) -> tuple[tuple[Issue, ...], bool]:
    """Renames and default-branch changes since the last run: reported once, then remembered."""
    issues: list[Issue] = []
    changed = (pa.path, pb.path) != (pair.a_path, pair.b_path)
    if changed and pa.path.lower() != pb.path.lower():
        issues.append(
            Issue(
                Outcome.ATTENTION,
                f"工程路径不一致：{name_a} 端 {pa.path}（原 {pair.a_path}），"
                f"{name_b} 端 {pb.path}（原 {pair.b_path}）；继续按 ID 同步，是否对齐请人工决定",
            )
        )
    for side_name, old, new in (
        (name_a, pair.a_default_branch, pa.default_branch),
        (name_b, pair.b_default_branch, pb.default_branch),
    ):
        if old != new:
            changed = True
            if old is not None and new is not None:
                issues.append(
                    Issue(
                        Outcome.ATTENTION,
                        f"{side_name} 端的默认分支由 {old} 改为 {new}（默认分支不同步，仅报告）",
                    )
                )
    return tuple(issues), changed


def _skip_reason(
    pa: ProjectView, pb: ProjectView, name_a: str, name_b: str
) -> tuple[ProjectDecision, str] | None:
    if pa.archived or pb.archived:
        where = name_a if pa.archived else name_b
        return ProjectDecision.SKIP_ARCHIVED, f"{where} 端的工程已归档，已跳过（推送会失败）"
    if not pa.writable or not pb.writable:
        where = name_a if not pa.writable else name_b
        return ProjectDecision.SKIP_NO_ACCESS, f"同步账号在 {where} 端没有推送权限，已跳过"
    return None


def _plan_new_pair(
    va: ProjectView, vb: ProjectView, a: SideProjects, b: SideProjects, scope: ProjectsConfig
) -> ProjectPlanItem | None:
    """Two unpaired projects share a path (both sides created it, or the first sync)."""
    if not scope.matches(va.path) or not (va.writable or vb.writable):
        return None
    skip = _skip_reason(va, vb, a.name, b.name)
    if skip is not None:
        decision, text = skip
        return ProjectPlanItem(
            decision, va.path, None, va, vb, issues=(Issue(Outcome.SKIPPED, text),)
        )
    return ProjectPlanItem(ProjectDecision.PAIR, va.path, None, va, vb)


def _plan_create(
    src: ProjectView,
    src_side: str,
    target: SideProjects,
    source: SideProjects,
    scope: ProjectsConfig,
) -> ProjectPlanItem | None:
    """A project exists on ``src_side`` only: copy it to the other side if the account may."""
    if not scope.matches(src.path):
        return None
    a, b = (src, None) if src_side == A else (None, src)

    def item(decision: ProjectDecision, outcome: Outcome, text: str) -> ProjectPlanItem:
        return ProjectPlanItem(decision, src.path, None, a, b, issues=(Issue(outcome, text),))

    if src.archived:
        return item(
            ProjectDecision.SKIP_ARCHIVED,
            Outcome.SKIPPED,
            f"{source.name} 端的工程已归档，不在对端创建",
        )
    if not src.writable:
        return None  # visible only (e.g. public): not ours to mirror
    clash = next((v for v in target.projects.values() if v.path.lower() == src.path.lower()), None)
    if clash is not None:
        return item(
            ProjectDecision.CANNOT_CREATE,
            Outcome.ATTENTION,
            f"{target.name} 端已有同路径工程（ID {clash.id}），但它已与别的工程配对，"
            "无法创建对应工程",
        )

    target_side = B if src_side == A else A
    if src.personal:
        if target.is_admin or src.namespace.lower() == target.username.lower():
            return ProjectPlanItem(
                ProjectDecision.CREATE,
                src.path,
                None,
                a,
                b,
                create=CreateSpec(target_side, src, src.namespace, ()),
            )
        return item(
            ProjectDecision.CANNOT_CREATE,
            Outcome.ATTENTION,
            f"个人命名空间 {src.namespace} 下的工程，同步账号无法在 {target.name} 端创建，"
            "请人工处理",
        )

    problem, missing = _creation_problem(src.namespace, target)
    if problem is not None:
        return item(ProjectDecision.CANNOT_CREATE, Outcome.ATTENTION, problem)
    return ProjectPlanItem(
        ProjectDecision.CREATE,
        src.path,
        None,
        a,
        b,
        create=CreateSpec(target_side, src, src.namespace, missing),
    )


def _creation_problem(namespace: str, target: SideProjects) -> tuple[str | None, tuple[str, ...]]:
    """Why the account cannot create a project in ``namespace`` on ``target`` (or None), and
    the groups that would have to be created first."""
    segments = namespace.split("/")
    depth = next(
        (n for n in range(len(segments), 0, -1) if "/".join(segments[:n]).lower() in target.groups),
        0,
    )
    missing = tuple("/".join(segments[:n]) for n in range(depth + 1, len(segments) + 1))
    if target.is_admin:
        return None, missing
    if depth == len(segments):
        if namespace.lower() in target.maintainer_groups:
            return None, missing
        return (
            f"同步账号在 {target.name} 端的群组 {namespace} 里不是 Maintainer，"
            "无法创建工程并完成首次推送",
            missing,
        )
    if depth == 0:
        if target.can_create_group:
            return None, missing
        return f"同步账号不能在 {target.name} 端创建顶层群组 {segments[0]}", missing
    parent = "/".join(segments[:depth])
    if parent.lower() in target.maintainer_groups:
        return None, missing
    return (
        f"同步账号在 {target.name} 端的群组 {parent} 里不是 Maintainer，"
        f"无法创建子群组 {missing[0]}",
        missing,
    )
