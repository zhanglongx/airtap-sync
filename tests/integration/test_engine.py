"""The project-level engine against two in-memory GitLabs."""

from collections.abc import Iterator

import pytest

from airtap_sync.core.events import Event, Outcome
from airtap_sync.gitsync.cache import remove_tree
from airtap_sync.gitsync.git import Repo
from tests.integration.engine_world import (
    EngineWorld,
    actions,
    commit_and_seed,
    pointer,
    problems,
)


@pytest.fixture
def world(tmp_path) -> Iterator[EngineWorld]:
    w = EngineWorld(tmp_path)
    yield w
    w.close()


def by_action(events: list[Event], action: str) -> list[Event]:
    return [e for e in events if e.action == action]


# -- creating the counterpart of a new project ---------------------------------------------------


def seed_team_app(w: EngineWorld, lfs: bytes = b"binary payload"):
    w.ga.add_group("team", role=50, visibility="internal", description="Team group")
    w.ga.add_group("team/sub", role=50, visibility="private", description="Sub group")
    project = w.ga.add_project("team/sub/app", description="the app", visibility="private")
    oid, text = pointer(lfs)
    w.ga.lfs[project.id].objects[oid] = lfs
    c1 = w.work.commit_file("data.bin", text)
    w.push(project, f"{c1}:refs/heads/main", f"{c1}:refs/heads/dev")
    w.work.tag("v1", annotated=True)
    w.push(project, "v1")
    return project, oid, lfs


def test_new_project_is_created_with_its_groups_data_and_default_branch(
    world: EngineWorld, monkeypatch
) -> None:
    src, oid, data = seed_team_app(world)
    order: list[str] = []
    original = Repo.push

    def recording_push(self, key, auth, updates, **kw):
        order.extend(u.ref for u in updates)
        return original(self, key, auth, updates, **kw)

    monkeypatch.setattr(Repo, "push", recording_push)

    events = world.run()
    assert problems(events) == [], events
    assert ("创建工程", Outcome.OK) in actions(events)

    # groups: copied name/description/visibility, nothing else
    team, sub = world.gb.groups["team"], world.gb.groups["team/sub"]
    assert (team.description, team.visibility, team.parent_id) == ("Team group", "internal", None)
    assert (sub.description, sub.visibility, sub.parent_id) == ("Sub group", "private", team.id)
    # project: copied metadata, LFS on, same default branch, same refs
    new = world.gb.project_at("team/sub/app")
    assert new is not None
    assert (new.name, new.description, new.visibility, new.lfs_enabled) == (
        "app",
        "the app",
        "private",
        True,
    )
    assert new.default_branch == "main"
    assert world.refs(new) == world.refs(src) and len(world.refs(new)) == 3
    assert world.gb.lfs[new.id].objects[oid] == data
    # the source's default branch went first
    assert order[0] == "refs/heads/main"
    # the pair is recorded with both ids
    (pair,) = world.state.list_pairs()
    assert (pair.a_id, pair.b_id) == (src.id, new.id)
    assert (pair.a_path, pair.b_path) == ("team/sub/app", "team/sub/app")
    assert pair.b_default_branch == "main"
    assert world.state.get_bases(pair.id)["refs/heads/main"] == world.refs(src)["refs/heads/main"]

    # the next run has nothing to do and creates nothing
    creations = len(world.gb.creations())
    assert world.run() == []
    assert len(world.gb.creations()) == creations


def test_project_that_exists_only_on_b_is_created_on_a(world: EngineWorld) -> None:
    world.gb.add_group("g", role=50)
    src = world.gb.add_project("g/p")
    commit_and_seed(world, src, "main")
    world.ga.add_group("g", role=40)  # the group exists on A, we are Maintainer there
    events = world.run()
    assert problems(events) == [], events
    new = world.ga.project_at("g/p")
    assert new is not None and world.refs(new) == world.refs(src)
    (pair,) = world.state.list_pairs()
    assert (pair.a_id, pair.b_id) == (new.id, src.id)


def test_empty_project_is_created_and_stays_empty(world: EngineWorld) -> None:
    world.ga.add_group("g", role=50)
    world.ga.add_project("g/empty", default_branch=None)
    world.gb.add_group("g", role=40)
    events = world.run()
    assert problems(events) == [] and ("创建工程", Outcome.OK) in actions(events)
    assert world.gb.project_at("g/empty") is not None
    assert not [c for c in world.gb.calls if c[0] == "set_default_branch"]


def test_missing_permission_is_reported_and_nothing_is_attempted(world: EngineWorld) -> None:
    world.ga.add_group("g", role=50)
    world.ga.add_project("g/p")
    world.gb.add_group("g", role=30)  # Developer: could create the project but not push to it
    events = world.run()
    assert actions(events) == [("无法创建", Outcome.ATTENTION)]
    assert "Maintainer" in events[0].detail
    assert world.gb.creations() == [] and world.state.list_pairs() == []


def test_creation_in_a_namespace_nobody_can_create_is_reported(tmp_path) -> None:
    w = EngineWorld(tmp_path, b={"can_create_group": False})
    try:
        w.ga.add_group("team", role=50)
        w.ga.add_project("team/p")
        events = w.run()
        assert (
            actions(events) == [("无法创建", Outcome.ATTENTION)] and "顶层群组" in events[0].detail
        )
    finally:
        w.close()


def test_a_taken_but_invisible_group_gives_a_readable_error(world: EngineWorld) -> None:
    world.ga.add_group("team", role=50)
    world.ga.add_project("team/p")
    world.gb.hidden_paths.add("team")  # exists on B, but the account cannot see it
    events = world.run()
    assert actions(events) == [("创建工程", Outcome.ERROR)]
    assert "看不到" in events[0].detail and "team" in events[0].detail
    assert world.state.list_pairs() == []


def test_a_failed_first_push_keeps_the_pair_so_the_next_run_continues(world: EngineWorld) -> None:
    src, _, _ = seed_team_app(world, lfs=b"x")
    holder = {}

    def block(project):
        holder["hook"] = world.reject_pushes(project)

    world.gb.on_project_created = block
    events = world.run()
    assert ("创建工程", Outcome.OK) in actions(events)
    assert any(e.outcome is Outcome.ERROR for e in events)
    # the default branch did not go through, so nothing else was pushed (it would have become
    # the default branch of the new project)
    assert world.refs(world.gb.project_at("team/sub/app")) == {}
    (pair,) = world.state.list_pairs()  # recorded before anything was pushed
    new = world.gb.project_at("team/sub/app")
    assert new is not None and pair.b_id == new.id
    creations = len(world.gb.creations())

    holder["hook"].unlink()  # the problem is fixed
    events = world.run()
    assert problems(events) == [], events
    assert len(world.gb.creations()) == creations  # not created a second time
    assert world.refs(new) == world.refs(src)
    assert world.gb.project_at("team/sub/app").default_branch == "main"


def test_visibility_that_the_target_group_does_not_allow_is_downgraded(world: EngineWorld) -> None:
    world.ga.add_group("g", role=50, visibility="public")
    world.ga.add_project("g/p", visibility="public")
    world.gb.add_group("g", role=40, visibility="private")  # more restricted than the source
    events = world.run()
    assert problems(events) == [], events
    new = world.gb.project_at("g/p")
    assert new is not None and new.visibility == "private"
    assert "可见性" in by_action(events, "创建工程")[0].detail


def test_personal_namespaces(tmp_path) -> None:
    w = EngineWorld(tmp_path)
    try:
        w.ga.add_project("sync/mine", personal=True, owner="sync")
        w.ga.add_project("alice/theirs", personal=True, owner="alice", role=30)
        events = w.run()
        assert ("创建工程", Outcome.OK) in actions(events)
        assert ("无法创建", Outcome.ATTENTION) in actions(events)
        mine = w.gb.project_at("sync/mine")
        assert mine is not None and mine.namespace_kind == "user"
        assert w.gb.project_at("alice/theirs") is None
    finally:
        w.close()


def test_admin_can_create_in_another_users_namespace(tmp_path) -> None:
    w = EngineWorld(tmp_path, b={"admin": True})
    try:
        w.ga.add_project("alice/theirs", personal=True, owner="alice", role=30)
        events = w.run()
        assert problems(events) == [], events
        assert ("find_user", "alice") in w.gb.calls
        created = w.gb.project_at("alice/theirs")
        assert created is not None and created.owner == "alice"
    finally:
        w.close()


# -- pairing, pausing, renames ----------------------------------------------------


def test_projects_with_the_same_path_are_paired_and_merged(world: EngineWorld) -> None:
    for g in (world.ga, world.gb):
        g.add_group("g", role=50)
    pa, pb = world.ga.add_project("g/p"), world.gb.add_project("g/p")
    c1 = commit_and_seed(world, pa, "main")
    world.push(pb, f"{c1}:refs/heads/main")
    c2 = world.work.commit("c2")
    world.push(pa, f"{c2}:refs/heads/main")
    events = world.run()
    assert ("配对", Outcome.OK) in actions(events) and ("快进", Outcome.OK) in actions(events)
    assert world.refs(pb)["refs/heads/main"] == c2
    assert len(world.state.list_pairs()) == 1
    assert world.run() == []


def make_synced_pair(w: EngineWorld):
    for g in (w.ga, w.gb):
        g.add_group("g", role=50)
    pa, pb = w.ga.add_project("g/p"), w.gb.add_project("g/p")
    c1 = commit_and_seed(w, pa, "main")
    w.push(pb, f"{c1}:refs/heads/main")
    assert problems(w.run()) == []
    return pa, pb


def test_deleted_project_pauses_reports_and_can_resume(world: EngineWorld) -> None:
    pa, pb = make_synced_pair(world)
    (pair,) = world.state.list_pairs()
    del world.gb.projects[pb.id]  # deleted on B
    events = world.run()
    assert actions(events) == [("暂停同步", Outcome.ATTENTION)]
    assert world.state.get_pair(pair.id).paused  # type: ignore[union-attr]
    # still paused: informational only, and the surviving side is left alone
    events = world.run()
    assert actions(events) == [("暂停中", Outcome.SKIPPED)]
    assert world.gb.creations() == []
    # the project comes back: syncing resumes
    world.gb.projects[pb.id] = pb
    events = world.run()
    assert ("恢复同步", Outcome.OK) in actions(events)
    assert not world.state.get_pair(pair.id).paused  # type: ignore[union-attr]


def test_pair_is_forgotten_when_both_sides_are_gone(world: EngineWorld) -> None:
    pa, pb = make_synced_pair(world)
    (pair,) = world.state.list_pairs()
    world.cache.open(pair.id, {"a": "file:///unused.git"})  # make sure there is a cache to drop
    assert world.cache.repo_path(pair.id).exists()
    del world.ga.projects[pa.id]
    del world.gb.projects[pb.id]
    events = world.run()
    assert actions(events) == [("移除工程对", Outcome.OK)]
    assert world.state.list_pairs() == [] and not world.cache.repo_path(pair.id).exists()


def test_rename_and_default_branch_change_are_reported_once(world: EngineWorld) -> None:
    pa, pb = make_synced_pair(world)
    world.ga.add_group("g2", role=50)
    pa.path_with_namespace, pa.namespace_full_path = "g2/p", "g2"  # moved on A, same project id
    events = world.run()
    assert actions(events) == [("提示", Outcome.ATTENTION)] and "路径不一致" in events[0].detail
    assert world.run() == []  # remembered
    pb.default_branch = "release"
    events = world.run()
    assert actions(events) == [("提示", Outcome.ATTENTION)] and "默认分支" in events[0].detail
    assert world.run() == []
    (pair,) = world.state.list_pairs()
    assert (pair.a_path, pair.b_default_branch) == ("g2/p", "release")


def test_archived_and_read_only_projects_are_skipped_without_alarm(world: EngineWorld) -> None:
    for g in (world.ga, world.gb):
        g.add_group("g", role=50)
    for path, kw in (("g/old", {"archived": True}), ("g/ro", {})):
        world.ga.add_project(path, **kw)
        world.gb.add_project(path, role=20 if path == "g/ro" else None)
    world.gb.groups["g"].role = 0  # read-only everywhere on B...
    world.gb.add_project("g/ok", role=50)
    world.ga.add_project("g/ok")
    events = world.run()
    assert not problems(events)
    assert {a for a, _ in actions(events)} <= {"跳过（归档）", "跳过（无权限）", "配对"}


def test_failures_are_isolated_per_project(world: EngineWorld) -> None:
    for g in (world.ga, world.gb):
        g.add_group("g", role=50)
    good_a, good_b = world.ga.add_project("g/good"), world.gb.add_project("g/good")
    bad_a, bad_b = world.ga.add_project("g/bad"), world.gb.add_project("g/bad")
    c1 = commit_and_seed(world, good_a, "main")
    world.push(good_b, f"{c1}:refs/heads/main")
    world.push(bad_a, f"{c1}:refs/heads/main")
    world.push(bad_b, f"{c1}:refs/heads/main")
    assert problems(world.run()) == []
    c2 = world.work.commit("c2")
    world.push(good_a, f"{c2}:refs/heads/main")
    world.push(bad_a, f"{c2}:refs/heads/main")
    remove_tree(bad_b.bare)  # the repository of one project disappears
    events = world.run()
    errors = [e for e in events if e.outcome is Outcome.ERROR]
    assert len(errors) == 1 and errors[0].subject == "g/bad"
    assert world.refs(good_b)["refs/heads/main"] == c2  # the other project was still synced


def test_project_glob_limits_the_run(world: EngineWorld) -> None:
    for g in (world.ga, world.gb):
        g.add_group("team", role=50)
        g.add_group("other", role=50)
    for path in ("team/a", "team/b", "other/c"):
        pa, pb = world.ga.add_project(path), world.gb.add_project(path)
        c = commit_and_seed(world, pa, "main")
        world.push(pb, f"{c}:refs/heads/main")
    world.work.commit("more")
    for path in ("team/a", "team/b", "other/c"):
        world.push(world.ga.project_at(path), "HEAD:refs/heads/main")
    events = world.run("team/*")
    assert {e.subject.split()[0] for e in events} == {"team/a", "team/b"}
    assert (
        world.refs(world.gb.project_at("other/c"))["refs/heads/main"]
        != world.refs(world.ga.project_at("other/c"))["refs/heads/main"]
    )


def test_include_and_exclude_come_from_the_config(tmp_path) -> None:
    w = EngineWorld(tmp_path, include=["team/*"], exclude=["team/sandbox/*"])
    try:
        w.ga.add_group("team", role=50)
        w.ga.add_group("team/sandbox", role=50)
        w.ga.add_group("other", role=50)
        for path in ("team/a", "team/sandbox/x", "other/y"):
            w.ga.add_project(path)
        w.gb.add_group("team", role=50)
        events = w.run()
        assert [e.subject for e in events if e.action == "创建工程"] == ["team/a"]
        assert w.gb.project_at("team/a") is not None and w.gb.project_at("other/y") is None
    finally:
        w.close()


def test_dry_run_creates_and_pushes_nothing(world: EngineWorld) -> None:
    src, _, _ = seed_team_app(world, lfs=b"dry")
    events = world.run(dry_run=True)
    assert ("创建工程", Outcome.PLANNED) in actions(events)
    assert "team/sub" in by_action(events, "创建工程")[0].detail
    assert world.gb.creations() == [] and world.state.list_pairs() == []
    assert src.bare.exists()


def test_dry_run_of_existing_pairs_shows_planned_actions(world: EngineWorld) -> None:
    pa, pb = make_synced_pair(world)
    c2 = world.work.commit("c2")
    world.push(pa, f"{c2}:refs/heads/main")
    before = world.refs(pb)
    events = world.run(dry_run=True)
    assert ("快进", Outcome.PLANNED) in actions(events)
    assert world.refs(pb) == before


@pytest.mark.parametrize("concurrency", [1, 8])
def test_observation_concurrency_does_not_change_the_result(tmp_path, concurrency: int) -> None:
    w = EngineWorld(tmp_path, concurrency=concurrency)
    try:
        for g in (w.ga, w.gb):
            g.add_group("g", role=50)
        for i in range(6):
            pa, pb = w.ga.add_project(f"g/p{i}"), w.gb.add_project(f"g/p{i}")
            c = commit_and_seed(w, pa, "main")
            if i % 2:
                w.push(pb, f"{c}:refs/heads/main")
        events = w.run()
        assert problems(events) == []
        assert len(w.state.list_pairs()) == 6
        for i in range(6):
            assert w.refs(w.ga.project_at(f"g/p{i}")) == w.refs(w.gb.project_at(f"g/p{i}"))
    finally:
        w.close()


def test_listing_failure_is_a_single_error(world: EngineWorld, monkeypatch) -> None:
    from airtap_sync.gitsync.gitlab import GitLabAuthError

    def broken(*a, **kw):
        raise GitLabAuthError(401, "GET", "user", "401 Unauthorized")

    monkeypatch.setattr(world.ga, "current_user", broken)
    events = world.run()
    assert len(events) == 1 and events[0].outcome is Outcome.ERROR and "401" in events[0].detail


# -- robustness ------------------------------------------------------------------------------------


def test_an_unexpected_exception_in_one_project_does_not_stop_the_others(
    world: EngineWorld, monkeypatch
) -> None:
    for g in (world.ga, world.gb):
        g.add_group("g", role=50)
    for name in ("one", "two"):
        pa, pb = world.ga.add_project(f"g/{name}"), world.gb.add_project(f"g/{name}")
        c = commit_and_seed(world, pa, "main")
        world.push(pb, f"{c}:refs/heads/main")
    assert problems(world.run()) == []
    for name in ("one", "two"):
        world.push(world.ga.project_at(f"g/{name}"), f"{world.work.commit(name)}:refs/heads/main")

    from airtap_sync.gitsync.engine import SyncEngine

    original = SyncEngine._sync_known

    def flaky(self, item, observed):
        if item.path == "g/one":
            raise RuntimeError("something unforeseen")
        return original(self, item, observed)

    monkeypatch.setattr(SyncEngine, "_sync_known", flaky)
    events = world.run()
    errors = [e for e in events if e.outcome is Outcome.ERROR]
    assert len(errors) == 1 and errors[0].subject == "g/one" and "unforeseen" in errors[0].detail
    assert world.refs(world.gb.project_at("g/two")) == world.refs(world.ga.project_at("g/two"))


def test_dry_run_of_two_unpaired_projects_with_the_same_path(world: EngineWorld) -> None:
    for g in (world.ga, world.gb):
        g.add_group("g", role=50)
    world.ga.add_project("g/p")
    world.gb.add_project("g/p")
    events = world.run(dry_run=True)
    assert actions(events) == [("配对", Outcome.PLANNED)]
    assert world.state.list_pairs() == []


def test_a_failing_default_branch_update_is_reported(world: EngineWorld, monkeypatch) -> None:
    from airtap_sync.gitsync.gitlab import GitLabError

    seed_team_app(world, lfs=b"x")

    def refuse(project_id: int, branch: str) -> None:
        raise GitLabError(403, "PUT", f"projects/{project_id}", "403 Forbidden")

    monkeypatch.setattr(world.gb, "set_default_branch", refuse)
    events = world.run()
    assert ("设置默认分支", Outcome.ERROR) in actions(events)
