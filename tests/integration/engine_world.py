"""Two in-memory GitLabs (backed by local bare repositories) plus state, cache and engine."""

import hashlib
import stat
from pathlib import Path

from airtap_sync.core.config import Config, parse_config
from airtap_sync.core.events import Event, Outcome
from airtap_sync.core.state import StateDb
from airtap_sync.gitsync.baseline import run_baseline
from airtap_sync.gitsync.cache import CacheManager
from airtap_sync.gitsync.engine import SyncEngine
from airtap_sync.gitsync.git import GitAuth, ls_remote
from airtap_sync.gitsync.state import GitState
from tests.conftest import Work, git
from tests.fakes import FakeApiSide, FakeGitLab, FProject


def pointer(data: bytes) -> tuple[str, str]:
    oid = hashlib.sha256(data).hexdigest()
    return oid, f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(data)}\n"


class EngineWorld:
    def __init__(
        self,
        root: Path,
        *,
        a: dict | None = None,
        b: dict | None = None,
        include: list[str] | None = None,
        exclude: list[str] | None = None,
        concurrency: int = 8,
        max_cache: int = 10**9,
    ) -> None:
        self.root = root
        (root / "ga").mkdir()
        (root / "gb").mkdir()
        self.ga = FakeGitLab(root / "ga", **(a or {}))
        self.gb = FakeGitLab(root / "gb", **(b or {}))
        self.sides = {
            "a": FakeApiSide("a", "office", self.ga),
            "b": FakeApiSide("b", "lab", self.gb),
        }
        raw = {
            "sides": {
                "a": {"name": "office", "url": "http://a.example", "token": "ta"},
                "b": {"name": "lab", "url": "http://b.example", "token": "tb"},
            },
            "projects": {"include": include or ["*"], "exclude": exclude or []},
            "sync": {"observe_concurrency": concurrency},
        }
        self.config: Config = parse_config(raw, root / "config.toml")
        self.db = StateDb(root / "state.db")
        self.state = GitState(self.db)
        self.cache = CacheManager(root / "cache", self.state, max_cache)
        self.work = Work(root / "work")

    # -- seeding ----------------------------------------------------------------------------

    def push(self, project: FProject, *refspecs: str) -> None:
        self.work.push(project.bare, *refspecs)

    def refs(self, project: FProject) -> dict[str, str]:
        return ls_remote(project.bare.as_uri(), GitAuth("x"))

    def reject_pushes(self, project: FProject, ref: str = "refs/heads/main") -> Path:
        hook = project.bare / "hooks" / "pre-receive"
        hook.write_text(
            "#!/bin/sh\n"
            f'while read old new ref; do if [ "$ref" = "{ref}" ]; then '
            'echo "GitLab: nope" >&2; exit 1; fi; done\n'
        )
        hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
        return hook

    # -- running ----------------------------------------------------------------------------

    def engine(self, *, dry_run: bool = False) -> SyncEngine:
        return SyncEngine(self.config, self.state, self.cache, self.sides, dry_run=dry_run)

    def run(self, *only: str, dry_run: bool = False) -> list[Event]:
        return self.engine(dry_run=dry_run).run(only)

    def baseline(self, *only: str) -> list[Event]:
        return run_baseline(self.config, self.state, self.sides, only=only)

    def close(self) -> None:
        self.db.close()


def actions(events: list[Event], outcome: Outcome | None = None) -> list[tuple[str, Outcome]]:
    return [(e.action, e.outcome) for e in events if outcome is None or e.outcome is outcome]


def problems(events: list[Event]) -> list[Event]:
    return [e for e in events if e.outcome in (Outcome.ERROR, Outcome.CONFLICT, Outcome.ATTENTION)]


def commit_and_seed(world: EngineWorld, project: FProject, *branches: str) -> str:
    """A commit on top of the work repo's history, pushed to ``project`` as the given branches."""
    sha = world.work.commit(f"seed {project.path_with_namespace}")
    world.push(project, *(f"{sha}:refs/heads/{b}" for b in branches))
    return sha


__all__ = [
    "EngineWorld",
    "actions",
    "commit_and_seed",
    "git",
    "pointer",
    "problems",
]
