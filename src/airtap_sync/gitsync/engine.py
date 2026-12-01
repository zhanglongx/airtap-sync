"""One synchronisation run over all projects: discover, plan projects, execute per project.

Observation of refs is concurrent; everything that changes something is executed one project
at a time. A failure in one project becomes an error event for that project only.
"""

import logging
from collections.abc import Mapping, Sequence
from fnmatch import fnmatchcase

from airtap_sync.core.config import Config
from airtap_sync.core.events import Event, Outcome
from airtap_sync.gitsync.actions import A, B, other
from airtap_sync.gitsync.cache import CacheManager
from airtap_sync.gitsync.discover import discover
from airtap_sync.gitsync.executor import PairSyncer
from airtap_sync.gitsync.gitlab import GitLabError
from airtap_sync.gitsync.observe import Observation, ObserveTarget, observe_refs
from airtap_sync.gitsync.project_planner import (
    ProjectDecision,
    ProjectPlanItem,
    ProjectView,
    SideProjects,
    plan_projects,
)
from airtap_sync.gitsync.provision import ProvisionError, describe, provision
from airtap_sync.gitsync.side import ApiSide, RemoteProject
from airtap_sync.gitsync.state import GitState, ProjectPair

log = logging.getLogger(__name__)

_LABEL = {
    ProjectDecision.SYNC: "提示",
    ProjectDecision.PAIR: "配对",
    ProjectDecision.CREATE: "创建工程",
    ProjectDecision.CANNOT_CREATE: "无法创建",
    ProjectDecision.PAUSE: "暂停同步",
    ProjectDecision.PAUSED: "暂停中",
    ProjectDecision.REMOVE_PAIR: "移除工程对",
    ProjectDecision.SKIP_ARCHIVED: "跳过（归档）",
    ProjectDecision.SKIP_NO_ACCESS: "跳过（无权限）",
}


def filter_items(items: Sequence[ProjectPlanItem], only: Sequence[str]) -> list[ProjectPlanItem]:
    """Keep the items whose path matches one of the ``--project`` globs (all if none given)."""
    if not only:
        return list(items)
    patterns = [p.lower() for p in only]
    return [i for i in items if any(fnmatchcase(i.path.lower(), p) for p in patterns)]


def _remote(view: ProjectView) -> RemoteProject:
    return RemoteProject(view.id, view.path)


class SyncEngine:
    def __init__(
        self,
        config: Config,
        state: GitState,
        cache: CacheManager,
        sides: Mapping[str, ApiSide],
        *,
        dry_run: bool = False,
    ) -> None:
        self.config = config
        self.state = state
        self.cache = cache
        self.sides = sides
        self.dry_run = dry_run
        self.syncer = PairSyncer(state, cache, sides, dry_run=dry_run)

    # -- the run --------------------------------------------------------------------

    def run(self, only: Sequence[str] = ()) -> list[Event]:
        try:
            infos = {key: discover(self.sides[key].name, self.sides[key].client) for key in (A, B)}
        except GitLabError as exc:
            return [Event("", "工程列表", "读取", Outcome.ERROR, str(exc))]
        pairs = self.state.list_pairs()
        items = filter_items(plan_projects(infos[A], infos[B], pairs, self.config.projects), only)

        syncable = [i for i in items if self._observable(i)]
        observed = observe_refs(
            self.sides,
            [ObserveTarget(i.a.id, _remote(i.a), _remote(i.b)) for i in syncable if i.a and i.b],
            self.config.sync.observe_concurrency,
        )
        events: list[Event] = []
        for item in items:
            try:
                events.extend(self._handle(item, infos, observed))
            except Exception as exc:  # noqa: BLE001 - one project must not stop the others
                log.exception("处理工程 %s 时出错", item.path)
                events.append(Event("", item.path, "处理", Outcome.ERROR, f"处理失败：{exc}"))
        return events

    @staticmethod
    def _observable(item: ProjectPlanItem) -> bool:
        return item.decision in (ProjectDecision.SYNC, ProjectDecision.PAIR) and bool(
            item.a and item.b
        )

    # -- one project -----------------------------------------------------------------

    def _event(
        self, item: ProjectPlanItem, outcome: Outcome, detail: str, action: str | None = None
    ) -> Event:
        return Event("", item.path, action or _LABEL[item.decision], outcome, detail)

    def _handle(
        self,
        item: ProjectPlanItem,
        infos: Mapping[str, SideProjects],
        observed: Mapping[int, Observation | Exception],
    ) -> list[Event]:
        events = [self._event(item, i.outcome, i.text) for i in item.issues]
        decision = item.decision
        if decision is ProjectDecision.REMOVE_PAIR:
            events.append(self._remove_pair(item))
        elif decision is ProjectDecision.PAUSE:
            if not self.dry_run and item.pair_id is not None:
                reason = item.issues[0].text if item.issues else "对端工程已删除"
                self.state.set_pair_state(item.pair_id, "paused", reason)
        elif decision is ProjectDecision.PAIR:
            events.extend(self._pair_new(item, observed))
        elif decision is ProjectDecision.CREATE:
            events.extend(self._create(item, infos))
        elif decision is ProjectDecision.SYNC:
            events.extend(self._sync_known(item, observed))
        return events

    def _remove_pair(self, item: ProjectPlanItem) -> Event:
        outcome = Outcome.PLANNED if self.dry_run else Outcome.OK
        if not self.dry_run and item.pair_id is not None:
            self.cache.remove(item.pair_id)
            self.state.remove_pair(item.pair_id)
        return self._event(item, outcome, "两端的工程都已不存在，已忘记这个工程对")

    # -- syncing a pair ----------------------------------------------------------------

    def _sync_known(
        self, item: ProjectPlanItem, observed: Mapping[int, Observation | Exception]
    ) -> list[Event]:
        assert item.a and item.b and item.pair_id is not None
        pair = self.state.get_pair(item.pair_id)
        assert pair is not None
        events: list[Event] = []
        if not self.dry_run:
            if item.resume:
                self.state.set_pair_state(pair.id, "active")
                events.append(
                    self._event(item, Outcome.OK, "两端的工程都回来了，恢复同步", "恢复同步")
                )
            if item.update_observed:
                self._remember(pair, item.a, item.b)
        views = {A: item.a, B: item.b}
        # A side that still has no default branch is an empty project, e.g. one whose first push
        # failed earlier: the other side's default branch must go first (and be set afterwards).
        empty = next(
            (
                k
                for k in (A, B)
                if views[k].default_branch is None and views[other(k)].default_branch
            ),
            None,
        )
        if empty is None:
            return events + self._sync_pair(pair, item.a, item.b, observed.get(item.a.id))
        src = views[other(empty)]
        return events + self._sync_new_target(pair, views, empty, src, observed.get(item.a.id))

    def _sync_new_target(
        self,
        pair: ProjectPair,
        views: dict[str, ProjectView],
        target_key: str,
        src: ProjectView,
        observation: Observation | Exception | None,
    ) -> list[Event]:
        """Sync a pair whose target side is (still) empty: default branch first, then settle it."""
        first = f"refs/heads/{src.default_branch}"
        events = self._sync_pair(pair, views[A], views[B], observation, first_ref=first)
        if not self.dry_run and not any(e.outcome is Outcome.ERROR for e in events):
            events.extend(self._settle_default_branch(pair, views, target_key, src))
        return events

    def _remember(self, pair: ProjectPair, a: ProjectView, b: ProjectView) -> None:
        self.state.update_pair_observed(
            pair.id,
            a_path=a.path,
            b_path=b.path,
            a_default_branch=a.default_branch,
            b_default_branch=b.default_branch,
        )

    def _pair_new(
        self, item: ProjectPlanItem, observed: Mapping[int, Observation | Exception]
    ) -> list[Event]:
        assert item.a and item.b
        if self.dry_run:
            return [
                self._event(
                    item, Outcome.PLANNED, "两端已有同路径的工程，将配对并按“无 base”规则合并"
                )
            ]
        pair_id = self.state.add_pair(
            item.a.id,
            item.b.id,
            item.a.path,
            item.b.path,
            item.a.default_branch,
            item.b.default_branch,
        )
        pair = self.state.get_pair(pair_id)
        assert pair is not None
        events = [self._event(item, Outcome.OK, "两端已有同路径的工程，已配对")]
        return events + self._sync_pair(pair, item.a, item.b, observed.get(item.a.id))

    def _sync_pair(
        self,
        pair: ProjectPair,
        a: ProjectView,
        b: ProjectView,
        observation: Observation | Exception | None,
        first_ref: str | None = None,
    ) -> list[Event]:
        if isinstance(observation, Exception):
            return [Event("", a.path, "读取引用", Outcome.ERROR, f"无法读取引用：{observation}")]
        return self.syncer.sync(pair, _remote(a), _remote(b), refs=observation, first_ref=first_ref)

    # -- creating the counterpart of a new project ------------------------------------------

    def _create(self, item: ProjectPlanItem, infos: Mapping[str, SideProjects]) -> list[Event]:
        spec = item.create
        assert spec is not None
        target_key = spec.target
        source_key = other(target_key)
        target, source = self.sides[target_key], self.sides[source_key]
        if self.dry_run:
            what = [f"群组 {g}" for g in spec.missing_groups] + [f"工程 {item.path}"]
            return [
                Event(
                    target.name,
                    item.path,
                    "创建工程",
                    Outcome.PLANNED,
                    "将创建：" + "、".join(what),
                )
            ]
        try:
            made = provision(spec, source, target)
        except (ProvisionError, GitLabError) as exc:
            return [Event(target.name, item.path, "创建工程", Outcome.ERROR, str(exc))]
        events = [Event(target.name, item.path, "创建工程", Outcome.OK, describe(made))]

        # Record the pair before anything is pushed: if the push fails, the next run continues
        # with this pair instead of trying to create the project again.
        src = spec.source
        new = ProjectView(
            made.project.id, made.project.path_with_namespace, made.project.namespace_full_path,
            made.project.default_branch, False, made.project.namespace_kind == "user", True,
        )  # fmt: skip
        views = {source_key: src, target_key: new}
        pair_id = self.state.add_pair(
            views[A].id,
            views[B].id,
            views[A].path,
            views[B].path,
            views[A].default_branch,
            views[B].default_branch,
        )
        pair = self.state.get_pair(pair_id)
        assert pair is not None
        if src.default_branch:
            return events + self._sync_new_target(pair, views, target_key, src, None)
        return events + self._sync_pair(pair, views[A], views[B], None)

    def _settle_default_branch(
        self, pair: ProjectPair, views: dict[str, ProjectView], target_key: str, src: ProjectView
    ) -> list[Event]:
        """GitLab makes the first pushed branch the default; make sure that is the right one."""
        target = self.sides[target_key]
        events: list[Event] = []
        try:
            current = target.client.get_project(views[target_key].id)
            if current is not None and current.default_branch != src.default_branch:
                target.client.set_default_branch(current.id, src.default_branch or "")
                events.append(
                    Event(
                        target.name, src.path, "设置默认分支", Outcome.OK, str(src.default_branch)
                    )
                )
                current = target.client.get_project(current.id)
            if current is not None:
                views[target_key] = ProjectView(
                    views[target_key].id, views[target_key].path, views[target_key].namespace,
                    current.default_branch, False, views[target_key].personal, True,
                )  # fmt: skip
                self._remember(pair, views[A], views[B])
        except GitLabError as exc:
            events.append(Event(target.name, src.path, "设置默认分支", Outcome.ERROR, str(exc)))
        return events
