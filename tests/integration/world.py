"""A complete little world for executor tests: two local bare 'GitLabs', state db and cache."""

import stat
from pathlib import Path

from airtap_sync.core.events import Event
from airtap_sync.core.state import StateDb
from airtap_sync.gitsync.cache import CacheManager
from airtap_sync.gitsync.executor import PairSyncer
from airtap_sync.gitsync.git import ls_remote
from airtap_sync.gitsync.side import RemoteProject
from airtap_sync.gitsync.state import GitState, ProjectPair
from tests.conftest import Work, git
from tests.fakes import FakeSide

PATH = "g/p"


class World:
    def __init__(self, root: Path, *, max_cache: int = 10**9) -> None:
        self.root = root
        self.db = StateDb(root / "state.db")
        self.state = GitState(self.db)
        self.cache = CacheManager(root / "cache", self.state, max_cache)
        self.side_a, self.side_b = FakeSide("a", "office"), FakeSide("b", "lab")
        self.bare = {}
        for key, side in (("a", self.side_a), ("b", self.side_b)):
            bare = root / f"{key}.git"
            git("init", "--bare", "--quiet", "-b", "main", bare)
            side.add_project(PATH, bare)
            self.bare[key] = bare
        self.work = Work(root / "work")
        self.pair_id = self.state.add_pair(1, 11, PATH, PATH, "main", "main")
        self.pair: ProjectPair = self.state.get_pair(self.pair_id)  # type: ignore[assignment]

    # -- seeding and inspecting the "servers" ------------------------------------

    def push(self, side: str, *refspecs: str) -> None:
        self.work.push(self.bare[side], *refspecs)

    def push_force(self, side: str, *refspecs: str) -> None:
        git("push", "--quiet", "--force", self.bare[side], *refspecs, cwd=self.work.path)

    def refs(self, side: str) -> dict[str, str]:
        return ls_remote(self.bare[side].as_uri(), self.side_a.auth)

    def regular(self, side: str) -> dict[str, str]:
        return {r: s for r, s in self.refs(side).items() if "/airtap/" not in r}

    def conflict_refs(self, side: str) -> dict[str, str]:
        return {r: s for r, s in self.refs(side).items() if "/airtap/conflict/" in r}

    def set_base(self, **refs: str) -> None:
        for name, sha in refs.items():
            self.state.set_base(self.pair_id, f"refs/heads/{name}", sha)

    def bases(self) -> dict[str, str]:
        return self.state.get_bases(self.pair_id)

    def reject_pushes_to(
        self, side: str, ref: str, message: str = "GitLab: blocked by test"
    ) -> None:
        hook = self.bare[side] / "hooks" / "pre-receive"
        hook.write_text(
            "#!/bin/sh\n"
            f'while read old new ref; do if [ "$ref" = "{ref}" ]; then echo "{message}" >&2; '
            "exit 1; fi; done\n"
        )
        hook.chmod(hook.stat().st_mode | stat.S_IXUSR)

    # -- running --------------------------------------------------------------------

    def syncer(self, *, dry_run: bool = False) -> PairSyncer:
        return PairSyncer(
            self.state, self.cache, {"a": self.side_a, "b": self.side_b}, dry_run=dry_run
        )

    def sync(self, *, dry_run: bool = False, **kwargs) -> list[Event]:
        return self.syncer(dry_run=dry_run).sync(
            self.pair, RemoteProject(1, PATH), RemoteProject(11, PATH), **kwargs
        )

    def close(self) -> None:
        self.db.close()
