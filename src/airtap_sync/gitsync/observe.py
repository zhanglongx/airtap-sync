"""Observation phase: read the refs of many projects concurrently (``git ls-remote``).

Observing is cheap and network-bound, so it runs on several threads; everything that changes
anything (fetch, push, state) happens afterwards, one project at a time.
"""

import logging
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from airtap_sync.gitsync.git import ls_remote
from airtap_sync.gitsync.side import RemoteProject, Side

log = logging.getLogger(__name__)

Observation = tuple[dict[str, str], dict[str, str]]  # (refs on side a, refs on side b)


@dataclass(frozen=True, slots=True)
class ObserveTarget:
    key: int  # whatever the caller wants to look the answer up by (e.g. project ID on side a)
    a: RemoteProject
    b: RemoteProject


def observe_refs(
    sides: Mapping[str, Side], targets: Sequence[ObserveTarget], concurrency: int
) -> dict[int, Observation | Exception]:
    """Heads and tags of both projects of every target; a failure is returned, not raised."""

    def one(target: ObserveTarget) -> Observation | Exception:
        try:
            refs = {
                key: ls_remote(sides[key].repo_url(project.path), sides[key].auth)
                for key, project in (("a", target.a), ("b", target.b))
            }
        except Exception as exc:  # noqa: BLE001 - reported per project, must not stop the run
            log.debug("读取 %s 的引用失败", target.a.path, exc_info=True)
            return exc
        return refs["a"], refs["b"]

    if not targets:
        return {}
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        results = list(pool.map(one, targets))
    return {t.key: r for t, r in zip(targets, results, strict=True)}
