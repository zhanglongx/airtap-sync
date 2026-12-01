"""Executor: turns the planner's decisions for one project pair into pushes, state and events.

The executor never decides anything about refs itself. It applies the planner's actions as
compare-and-swap operations (a push that finds the ref changed is "skipped, try again next run"),
transfers LFS objects before the refs that need them, and only advances the base snapshot once
every action of a ref succeeded.
"""

import logging
import time
from collections.abc import Mapping, Sequence

from airtap_sync.core.events import Event, Outcome
from airtap_sync.core.proc import ProcError, ProcTimeoutError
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
    other,
)
from airtap_sync.gitsync.cache import CacheManager
from airtap_sync.gitsync.git import RefResult, RefUpdate, Repo, ls_remote
from airtap_sync.gitsync.lfs import LfsError, pointers_in, transfer
from airtap_sync.gitsync.planner import ConflictRecord, RefPlanInput, plan_refs
from airtap_sync.gitsync.side import RemoteProject, Side
from airtap_sync.gitsync.state import GitState, ProjectPair

log = logging.getLogger(__name__)

# Errors of the git/LFS/network layer that fail one action (or one project) but not the run.
_RECOVERABLE = (ProcError, ProcTimeoutError, LfsError, FileNotFoundError, OSError)

# A project that took at least this long gets its duration in the report (big cold clones).
SLOW_SECONDS = 30.0

_ISSUE_LABEL = {
    Decision.CONFLICT: "冲突",
    Decision.TAG_CONFLICT: "tag 冲突",
    Decision.RESTORE: "删除与修改冲突",
}


class _Stop(Exception):
    """The project cannot be processed any further this run (the reason is already an event)."""


class _StaleObservation(Exception):
    """A commit from the snapshot is not in the cache: the ref moved while we were looking."""


def describe_push_failure(reason: str, remote_messages: str) -> str:
    """A readable explanation of a rejected push, from git's reason and GitLab's remote lines."""
    remote_lines = [
        line.removeprefix("remote:").strip()
        for line in remote_messages.splitlines()
        if line.startswith("remote:") and line.removeprefix("remote:").strip()
    ]
    text = " ".join(remote_lines)
    known = (
        ("You are not allowed to push", "同步账号没有该工程的推送权限"),
        ("not allowed to force push", "受保护分支不允许强制推送"),
        ("default branch of a project cannot be deleted", "默认分支不能删除"),
        ("protected branch", "受保护分支不允许该操作"),
        ("default branch", "同步账号不是该工程的 Maintainer，无法创建默认分支"),
        ("LFS objects are missing", "对端缺少 LFS 对象"),
    )
    for needle, message in known:
        if needle in text or needle in reason:
            return f"{message}（{reason}）"
    if "failed to update ref" in reason:
        return f"引用名冲突（已有同名的上级或下级分支）（{reason}）"
    return f"{reason}；{text}" if text else reason


class PairSyncer:
    """Synchronises the refs of project pairs."""

    def __init__(
        self,
        state: GitState,
        cache: CacheManager,
        sides: Mapping[str, Side],
        *,
        dry_run: bool = False,
    ) -> None:
        self.state = state
        self.cache = cache
        self.sides = sides
        self.dry_run = dry_run

    def sync(
        self,
        pair: ProjectPair,
        a: RemoteProject,
        b: RemoteProject,
        *,
        refs: tuple[Mapping[str, str], Mapping[str, str]] | None = None,
        first_ref: str | None = None,
    ) -> list[Event]:
        """Sync one pair. ``refs`` are already observed ref snapshots; ``first_ref`` is pushed first
        (the default branch of a new project, which GitLab turns into the default branch)."""
        run = _PairRun(self, pair, {A: a, B: b})
        try:
            run.execute(refs, first_ref)
        except _Stop:
            pass
        except _RECOVERABLE as exc:  # defensive: anything unexpected stays inside this project
            run.error(f"{a.path}", "同步", f"处理失败：{exc}")
        finally:
            run.finish()
        return run.events


class _PairRun:
    """State of one ``PairSyncer.sync`` call."""

    def __init__(
        self, owner: PairSyncer, pair: ProjectPair, projects: dict[str, RemoteProject]
    ) -> None:
        self.o = owner
        self.pair = pair
        self.projects = projects
        self.path = projects[A].path
        self.events: list[Event] = []
        self.repo: Repo | None = None
        self.fetched: set[str] = set()
        self.started = time.monotonic()
        self.fetch_seconds = 0.0

    # -- events ---------------------------------------------------------------

    def _name(self, key: str) -> str:
        return self.o.sides[key].name if key else ""

    def emit(self, key: str, subject: str, action: str, outcome: Outcome, detail: str = "") -> None:
        self.events.append(Event(self._name(key), subject, action, outcome, detail))

    def error(self, subject: str, action: str, detail: str, key: str = "") -> None:
        self.emit(key, subject, action, Outcome.ERROR, detail)

    # -- repository -----------------------------------------------------------

    def _open(self) -> Repo:
        if self.repo is None:
            urls = {k: self.o.sides[k].repo_url(p.path) for k, p in self.projects.items()}
            self.repo = self.o.cache.open(self.pair.id, urls)
        return self.repo

    def _fetch(self, *keys: str) -> Repo:
        repo = self._open()
        for key in keys:
            if key in self.fetched:
                continue
            side = self.o.sides[key]
            began = time.monotonic()
            try:
                repo.fetch(key, side.auth)
            except _RECOVERABLE as exc:
                self.error(self.path, "获取", f"从 {side.name} 端获取失败：{exc}", key)
                raise _Stop from exc
            finally:
                self.fetch_seconds += time.monotonic() - began
            self.fetched.add(key)
        return repo

    def finish(self) -> None:
        if self.repo is None:
            return
        elapsed = time.monotonic() - self.started
        if elapsed >= SLOW_SECONDS:
            self.emit(
                "",
                self.path,
                "耗时",
                Outcome.OK,
                f"{elapsed:.0f} 秒（其中从两端获取 {self.fetch_seconds:.0f} 秒）",
            )
        report = self.o.cache.finish(self.pair.id)
        if report.over_limit:
            self.emit(
                "",
                self.path,
                "缓存超限",
                Outcome.OK,
                f"该工程的缓存仓库（{report.size} 字节）已超过缓存上限，已暂时允许超出",
            )

    # -- the run ------------------------------------------------------------------

    def execute(
        self,
        refs: tuple[Mapping[str, str], Mapping[str, str]] | None,
        first_ref: str | None,
    ) -> None:
        a_refs, b_refs = refs if refs is not None else self._observe()
        records = {
            (c.side, c.ref): ConflictRecord(c.source_ref, c.sha)
            for c in self.o.state.get_conflict_refs(self.pair.id)
        }
        inp = RefPlanInput(
            self.o.sides[A].name,
            self.o.sides[B].name,
            self.o.state.get_bases(self.pair.id),
            a_refs,
            b_refs,
            records,
        )
        try:
            plans = plan_refs(inp, self._is_ancestor)
        except _StaleObservation:
            self.emit(
                "",
                self.path,
                "规划",
                Outcome.SKIPPED,
                "分支在观察之后又变化了，缓存里没有对应提交，下次再试",
            )
            return
        for plan in sorted(plans, key=lambda p: (p.ref != first_ref, p.ref)):
            before = len(self.events)
            self._run_plan(plan)
            if plan.ref == first_ref and any(
                e.outcome in (Outcome.ERROR, Outcome.SKIPPED) for e in self.events[before:]
            ):
                # GitLab turns the first pushed branch into the default (protected) branch:
                # if the intended one did not go through, push nothing else.
                self.emit(
                    "", self.path, "推送", Outcome.SKIPPED, f"{plan.ref} 未能推送，其余分支暂不推送"
                )
                raise _Stop

    def _observe(self) -> tuple[dict[str, str], dict[str, str]]:
        found: dict[str, dict[str, str]] = {}
        for key in (A, B):
            side = self.o.sides[key]
            try:
                found[key] = ls_remote(side.repo_url(self.projects[key].path), side.auth)
            except _RECOVERABLE as exc:
                self.error(self.path, "读取引用", f"无法读取 {side.name} 端的引用：{exc}", key)
                raise _Stop from exc
        return found[A], found[B]

    def _is_ancestor(self, old: str, new: str) -> bool:
        repo = self._fetch(A, B)
        try:
            return repo.is_ancestor(old, new)
        except ProcError as exc:
            raise _StaleObservation from exc

    # -- applying a plan ----------------------------------------------------------

    def _run_plan(self, plan: RefPlan) -> None:
        subject = f"{self.path} {plan.ref}"
        ok = True
        for action in plan.actions:
            if not self._apply(action, plan, subject):
                ok = False
                break
        if ok:
            self._update_base(plan)
            for action in plan.housekeeping:
                self._apply(action, plan, subject)
        label = _ISSUE_LABEL.get(plan.decision, "提示")
        for issue in plan.issues:
            self._issue(subject, label, issue)

    def _issue(self, subject: str, label: str, issue: Issue) -> None:
        self.emit("", subject, label, issue.outcome, issue.text)

    def _update_base(self, plan: RefPlan) -> None:
        if self.o.dry_run:
            return
        if plan.base_op == "set":
            assert plan.base_sha is not None
            self.o.state.set_base(self.pair.id, plan.ref, plan.base_sha)
        elif plan.base_op == "clear":
            self.o.state.delete_base(self.pair.id, plan.ref)

    def _apply(self, action: Action, plan: RefPlan, subject: str) -> bool:
        if isinstance(action, ForgetConflict):
            if not self.o.dry_run:
                self.o.state.delete_conflict_ref(self.pair.id, action.side, action.ref)
            return True
        label, detail = self._describe(action)
        side = self.o.sides[action.side]
        if self.o.dry_run:
            self.emit(action.side, subject, label, Outcome.PLANNED, detail)
            return True
        try:
            if isinstance(action, UpdateRef):
                result = self._update(action, subject)
            else:
                result = self._delete(action)
        except _RECOVERABLE as exc:
            self.error(subject, label, f"{side.name} 端：{exc}", action.side)
            return False
        if result.ok:
            self.emit(action.side, subject, label, Outcome.OK, detail)
            self._record_conflict_state(action)
            return True
        if result.stale:
            self.emit(
                action.side, subject, label, Outcome.SKIPPED, "对端在规划之后又被修改，下次再试"
            )
        else:
            self.error(subject, label, f"{side.name} 端：{result.reason}", action.side)
        return False

    def _describe(self, action: Action) -> tuple[str, str]:
        if isinstance(action, DeleteRef):
            label = "删除冲突分支" if action.conflict_source else "删除"
            return label, f"{action.ref}（{action.expected[:8]}）"
        assert isinstance(action, UpdateRef)
        if action.conflict_source:
            if action.old is None:
                return "创建冲突分支", f"{action.ref} -> {action.new[:8]}"
            label = "登记冲突分支" if action.old == action.new else "更新冲突分支"
            return label, f"{action.ref} {action.old[:8]}..{action.new[:8]}"
        if action.old is None:
            return "创建", f"{action.ref} -> {action.new[:8]}"
        return "快进", f"{action.ref} {action.old[:8]}..{action.new[:8]}"

    def _update(self, action: UpdateRef, subject: str) -> RefResult:
        target = self.o.sides[action.side]
        repo = self._fetch(A, B)
        self._transfer_lfs(repo, action, subject)
        update = RefUpdate(action.ref, action.new, action.old, force=action.force)
        pushed = repo.push(target.key, target.auth, [update])
        return self._single(pushed.results, pushed.remote_messages)

    def _delete(self, action: DeleteRef) -> RefResult:
        target = self.o.sides[action.side]
        repo = self._open()
        pushed = repo.push(target.key, target.auth, [RefUpdate(action.ref, None, action.expected)])
        return self._single(pushed.results, pushed.remote_messages)

    @staticmethod
    def _single(results: Sequence[RefResult], remote_messages: str) -> RefResult:
        (result,) = results
        if result.ok or result.stale:
            return result
        return RefResult(
            result.ref,
            False,
            result.summary,
            describe_push_failure(result.reason, remote_messages),
        )

    def _transfer_lfs(self, repo: Repo, action: UpdateRef, subject: str) -> None:
        """Copy the LFS objects of the new commits to the target before the ref is pushed."""
        source_key = other(action.side)
        target, source = self.o.sides[action.side], self.o.sides[source_key]
        blobs = repo.blobs_introduced([action.new], [f"refs/airtap/{action.side}/*"])
        objects = pointers_in(blobs)
        if not objects:
            return
        target_project, source_project = self.projects[action.side], self.projects[source_key]
        target.ensure_lfs_enabled(target_project)
        stats = transfer(
            objects,
            source.lfs_endpoint(source_project),
            target.lfs_endpoint(target_project),
            self.o.cache.tmp_dir(),
        )
        if stats.transferred:
            self.emit(
                action.side,
                subject,
                "传输 LFS 对象",
                Outcome.OK,
                f"{stats.transferred} 个（共 {stats.bytes} 字节，涉及 {stats.needed} 个）",
            )

    def _record_conflict_state(self, action: Action) -> None:
        if isinstance(action, UpdateRef) and action.conflict_source:
            self.o.state.set_conflict_ref(
                self.pair.id, action.side, action.ref, action.conflict_source, action.new
            )
        elif isinstance(action, DeleteRef) and action.conflict_source:
            self.o.state.delete_conflict_ref(self.pair.id, action.side, action.ref)
