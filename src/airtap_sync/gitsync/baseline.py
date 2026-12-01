"""``baseline``: initialise the base snapshot after both GitLabs were restored from backups.

Projects are paired by path; every ref that is identical on both sides becomes the base. Refs
that differ (or exist on one side only) get no base, so the first sync treats them under the
"no base" rules: fast-forward when possible, conflict branches when diverged.
"""

import logging
from collections.abc import Mapping, Sequence

from airtap_sync.core.config import Config
from airtap_sync.core.events import Event, Outcome
from airtap_sync.gitsync.actions import A, B
from airtap_sync.gitsync.discover import discover
from airtap_sync.gitsync.engine import filter_items
from airtap_sync.gitsync.gitlab import GitLabError
from airtap_sync.gitsync.observe import ObserveTarget, observe_refs
from airtap_sync.gitsync.planner import is_regular_ref
from airtap_sync.gitsync.project_planner import ProjectDecision, ProjectPlanItem, plan_projects
from airtap_sync.gitsync.side import ApiSide, RemoteProject
from airtap_sync.gitsync.state import GitState

log = logging.getLogger(__name__)


def run_baseline(
    config: Config,
    state: GitState,
    sides: Mapping[str, ApiSide],
    *,
    only: Sequence[str] = (),
) -> list[Event]:
    try:
        infos = {key: discover(sides[key].name, sides[key].client) for key in (A, B)}
    except GitLabError as exc:
        return [Event("", "工程列表", "读取", Outcome.ERROR, str(exc))]
    pairs = state.list_pairs()
    items = filter_items(plan_projects(infos[A], infos[B], pairs, config.projects), only)
    events: list[Event] = []
    if pairs:
        events.append(
            Event("", "工程对", "已有", Outcome.SKIPPED, f"已有 {len(pairs)} 个工程对，保持不变")
        )

    to_pair = [i for i in items if i.decision is ProjectDecision.PAIR and i.a and i.b]
    observed = observe_refs(
        sides,
        [ObserveTarget(i.a.id, RemoteProject(i.a.id, i.a.path), RemoteProject(i.b.id, i.b.path))
         for i in to_pair if i.a and i.b],
        config.sync.observe_concurrency,
    )  # fmt: skip
    for item in items:
        if item.decision is not ProjectDecision.PAIR:
            events.extend(_other(item))
            continue
        assert item.a and item.b
        result = observed[item.a.id]
        if isinstance(result, Exception):
            events.append(
                Event("", item.path, "读取引用", Outcome.ERROR, f"无法读取引用：{result}")
            )
            continue
        a_refs = {r: s for r, s in result[0].items() if is_regular_ref(r)}
        b_refs = {r: s for r, s in result[1].items() if is_regular_ref(r)}
        pair_id = state.add_pair(
            item.a.id, item.b.id, item.a.path, item.b.path,
            item.a.default_branch, item.b.default_branch,
        )  # fmt: skip
        same = {r: s for r, s in a_refs.items() if b_refs.get(r) == s}
        for ref, sha in same.items():
            state.set_base(pair_id, ref, sha)
        everything = set(a_refs) | set(b_refs)
        different = sorted(everything - set(same))
        events.append(
            Event(
                "",
                item.path,
                "建立基准",
                Outcome.OK,
                f"共 {len(everything)} 个 ref，一致 {len(same)} 个，不一致 {len(different)} 个",
            )
        )
        for ref in different:
            detail = (
                f"A={_short(a_refs.get(ref))} B={_short(b_refs.get(ref))}"
                "（不写入基准，同步时按“无 base”规则处理）"
            )
            events.append(Event("", f"{item.path} {ref}", "基准差异", Outcome.SKIPPED, detail))
    return events


def _short(sha: str | None) -> str:
    return "不存在" if sha is None else sha[:8]


def _other(item: ProjectPlanItem) -> list[Event]:
    """Projects that are not paired by baseline: say why, briefly."""
    events = [Event("", item.path, "跳过", i.outcome, i.text) for i in item.issues]
    if item.decision is ProjectDecision.CREATE:
        events.append(
            Event(
                "",
                item.path,
                "跳过",
                Outcome.SKIPPED,
                "只存在于一端，baseline 不创建，首次同步时创建",
            )
        )
    return events
