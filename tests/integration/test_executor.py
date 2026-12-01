"""The executor against two local bare repositories (no GitLab, no network)."""

import hashlib
from collections.abc import Iterator

import pytest

from airtap_sync.core.events import Event, Outcome
from airtap_sync.gitsync.cache import remove_tree
from airtap_sync.gitsync.git import Repo
from airtap_sync.gitsync.lfs import LfsError
from tests.conftest import git
from tests.integration.world import PATH, World

MAIN = "refs/heads/main"
CONF_A = "refs/heads/airtap/conflict/lab/main"  # on side a (office), holds lab's version
CONF_B = "refs/heads/airtap/conflict/office/main"  # on side b (lab), holds office's version


@pytest.fixture
def world(tmp_path) -> Iterator[World]:
    w = World(tmp_path)
    yield w
    w.close()


def outcomes(events: list[Event]) -> list[tuple[str, Outcome]]:
    return [(e.action, e.outcome) for e in events]


def seed_in_sync(w: World) -> str:
    """Both sides at the same first commit, recorded as the base."""
    c1 = w.work.commit("c1")
    w.push("a", "main")
    w.push("b", "main")
    w.set_base(main=c1)
    return c1


# -- the quick path -----------------------------------------------------------------


def test_nothing_changed_means_no_cache_and_no_events(world: World) -> None:
    seed_in_sync(world)
    assert world.sync() == []
    assert not world.cache.repo_path(world.pair_id).exists()  # never cloned
    assert world.state.list_cache_lru() == []


def test_empty_projects_are_quiet(world: World) -> None:
    assert world.sync() == []


# -- branches -------------------------------------------------------------------------


@pytest.mark.parametrize(("moved", "behind"), [("a", "b"), ("b", "a")])
def test_fast_forward_in_both_directions(world: World, moved: str, behind: str) -> None:
    c1 = seed_in_sync(world)
    c2 = world.work.commit("c2", parent=c1)
    world.push(moved, f"{c2}:refs/heads/main")
    events = world.sync()
    assert outcomes(events) == [("快进", Outcome.OK)]
    assert events[0].side == ("lab" if behind == "b" else "office")
    assert events[0].subject == f"{PATH} {MAIN}"
    assert world.regular(behind) == {MAIN: c2} and world.regular(moved) == {MAIN: c2}
    assert world.bases() == {MAIN: c2}
    assert world.state.list_cache_lru()[0].pair_id == world.pair_id


def test_new_branches_and_tags_are_copied(world: World) -> None:
    c1 = seed_in_sync(world)
    c2 = world.work.commit("c2", parent=c1)
    tag_obj = world.work.tag("v1", annotated=True)
    world.push("a", f"{c2}:refs/heads/feature/x", "v1")
    world.push("b", f"{c1}:refs/heads/other")
    events = world.sync()
    assert sorted(outcomes(events)) == [("创建", Outcome.OK)] * 3
    assert world.regular("b")["refs/heads/feature/x"] == c2
    assert world.regular("b")["refs/tags/v1"] == tag_obj  # the tag object, not just the commit
    assert world.regular("a")["refs/heads/other"] == c1
    assert world.bases()["refs/tags/v1"] == tag_obj


def test_deletion_is_propagated_and_forgotten(world: World) -> None:
    c1 = seed_in_sync(world)
    world.push("a", f"{c1}:refs/heads/topic")
    world.push("b", f"{c1}:refs/heads/topic")
    world.set_base(topic=c1)
    world.push("a", ":refs/heads/topic")
    events = world.sync()
    assert outcomes(events) == [("删除", Outcome.OK)]
    assert "refs/heads/topic" not in world.regular("b")
    assert "refs/heads/topic" not in world.bases()


def test_modification_beats_deletion(world: World) -> None:
    c1 = seed_in_sync(world)
    c2 = world.work.commit("c2", parent=c1)
    world.push("a", f"{c1}:refs/heads/topic")
    world.push("b", f"{c2}:refs/heads/topic")
    world.set_base(topic=c1)
    world.push("a", ":refs/heads/topic")
    events = world.sync()
    assert ("创建", Outcome.OK) in outcomes(events)
    assert ("删除与修改冲突", Outcome.ATTENTION) in outcomes(events)
    assert world.regular("a")["refs/heads/topic"] == c2


def test_tag_conflict_is_reported_and_nothing_is_touched(world: World) -> None:
    c1 = seed_in_sync(world)
    c2 = world.work.commit("c2", parent=c1)
    world.push("a", f"{c1}:refs/tags/v1")
    world.push("b", f"{c2}:refs/tags/v1")
    events = world.sync()
    assert outcomes(events) == [("tag 冲突", Outcome.CONFLICT)]
    assert world.regular("a")["refs/tags/v1"] == c1 and world.regular("b")["refs/tags/v1"] == c2
    assert "refs/tags/v1" not in world.bases()


# -- conflicts --------------------------------------------------------------------------


def test_conflict_lifecycle(world: World) -> None:
    c1 = seed_in_sync(world)
    a2 = world.work.commit("a2", parent=c1)
    b2 = world.work.commit("b2", parent=c1)
    world.push("a", f"{a2}:refs/heads/main")
    world.push("b", f"{b2}:refs/heads/main")

    # 1. diverged: each side gets the other's version on a conflict branch, branches stay put
    events = world.sync()
    assert sorted(outcomes(events)) == [
        ("冲突", Outcome.CONFLICT),
        ("创建冲突分支", Outcome.OK),
        ("创建冲突分支", Outcome.OK),
    ]
    assert world.regular("a")[MAIN] == a2 and world.regular("b")[MAIN] == b2
    assert world.conflict_refs("a") == {CONF_A: b2}
    assert world.conflict_refs("b") == {CONF_B: a2}
    assert world.bases() == {MAIN: c1}
    assert {(c.side, c.ref, c.sha) for c in world.state.get_conflict_refs(world.pair_id)} == {
        ("a", CONF_A, b2),
        ("b", CONF_B, a2),
    }

    # 2. still diverged: reported again, nothing is pushed
    assert outcomes(world.sync()) == [("冲突", Outcome.CONFLICT)]

    # 3. the other side was rebased: the program follows with a forced update of its own branch
    b3 = world.work.commit("b3", parent=c1)
    world.push_force("b", f"{b3}:refs/heads/main")
    events = world.sync()
    assert ("更新冲突分支", Outcome.OK) in outcomes(events)
    assert world.conflict_refs("a") == {CONF_A: b3}
    assert world.conflict_refs("b") == {CONF_B: a2}

    # 4. a human merges b's rebased branch into a's on side a; the merge fast-forwards b,
    #    and the conflict branches disappear
    git("checkout", "--quiet", "--detach", a2, cwd=world.work.path)
    git("merge", "--no-edit", "--no-ff", b3, cwd=world.work.path)
    merged = git("rev-parse", "HEAD", cwd=world.work.path)
    world.push("a", f"{merged}:refs/heads/main")
    events = world.sync()
    assert ("快进", Outcome.OK) in outcomes(events)
    assert outcomes(events).count(("删除冲突分支", Outcome.OK)) == 2
    assert world.regular("a")[MAIN] == world.regular("b")[MAIN] == merged
    assert world.conflict_refs("a") == {} and world.conflict_refs("b") == {}
    assert world.state.get_conflict_refs(world.pair_id) == []
    assert world.bases() == {MAIN: merged}
    assert world.sync() == []  # and it stays quiet


def test_hand_edited_conflict_branch_is_kept_and_reported(world: World) -> None:
    c1 = seed_in_sync(world)
    a2 = world.work.commit("a2", parent=c1)
    b2 = world.work.commit("b2", parent=c1)
    world.push("a", f"{a2}:refs/heads/main")
    world.push("b", f"{b2}:refs/heads/main")
    world.sync()
    # someone commits on the conflict branch of side a, then the real conflict gets resolved
    extra = world.work.commit("hand edit", parent=b2)
    world.push("a", f"{extra}:{CONF_A}")
    world.push_force("b", f"{a2}:refs/heads/main")  # b now simply equals a: the conflict is gone
    events = world.sync()
    assert ("提示", Outcome.ATTENTION) in outcomes(events)
    assert world.conflict_refs("a") == {CONF_A: extra}  # kept
    assert world.conflict_refs("b") == {}  # the untouched one was removed
    assert [c.side for c in world.state.get_conflict_refs(world.pair_id)] == ["a"]


# -- races and failures ------------------------------------------------------------------


def test_a_ref_that_changed_after_observation_is_skipped_not_failed(world: World) -> None:
    c1 = seed_in_sync(world)
    c2 = world.work.commit("c2", parent=c1)
    world.push("a", f"{c2}:refs/heads/main")
    snapshot = (world.refs("a"), world.refs("b"))  # observed: a is ahead, b at c1
    moved = world.work.commit("someone else", parent=c1)
    world.push_force("b", f"{moved}:refs/heads/main")  # b changes before we get to push
    events = world.sync(refs=snapshot)
    assert outcomes(events) == [("快进", Outcome.SKIPPED)]
    assert world.regular("b")[MAIN] == moved and world.bases() == {MAIN: c1}
    # next run sees the new situation and records the divergence
    assert ("冲突", Outcome.CONFLICT) in outcomes(world.sync())


def test_a_commit_missing_from_the_cache_means_try_again_later(world: World) -> None:
    c1 = seed_in_sync(world)
    ghost = "9" * 40
    events = world.sync(refs=({MAIN: ghost}, {MAIN: c1}))
    assert outcomes(events) == [("规划", Outcome.SKIPPED)]
    assert world.bases() == {MAIN: c1}


def test_rejected_push_is_an_error_and_other_refs_still_go_through(world: World) -> None:
    c1 = seed_in_sync(world)
    c2 = world.work.commit("c2", parent=c1)
    world.push("a", f"{c2}:refs/heads/blocked", f"{c2}:refs/heads/main")
    world.reject_pushes_to("b", "refs/heads/blocked", "GitLab: no way")
    events = world.sync()
    by_subject = {e.subject.split()[-1]: e for e in events}
    assert by_subject["refs/heads/blocked"].outcome is Outcome.ERROR
    assert "no way" in by_subject["refs/heads/blocked"].detail
    assert by_subject[MAIN].outcome is Outcome.OK
    assert "refs/heads/blocked" not in world.regular("b") and world.regular("b")[MAIN] == c2
    assert "refs/heads/blocked" not in world.bases() and world.bases()[MAIN] == c2


def test_failed_action_stops_that_ref_and_keeps_the_base(world: World) -> None:
    c1 = seed_in_sync(world)
    c2 = world.work.commit("c2", parent=c1)
    world.push("a", f"{c2}:refs/heads/main")
    world.reject_pushes_to("b", MAIN)
    events = world.sync()
    assert outcomes(events) == [("快进", Outcome.ERROR)]
    assert world.bases() == {MAIN: c1}


def test_unreachable_side_is_an_error_event(world: World, tmp_path) -> None:
    seed_in_sync(world)
    remove_tree(world.bare["b"])
    events = world.sync()
    assert [e.outcome for e in events] == [Outcome.ERROR]
    assert events[0].side == "lab" and "无法读取" in events[0].detail
    assert not world.cache.repo_path(world.pair_id).exists()


def test_fetch_failure_is_an_error_event(world: World, monkeypatch) -> None:
    c1 = seed_in_sync(world)
    c2 = world.work.commit("c2", parent=c1)
    world.push("a", f"{c2}:refs/heads/main")

    def broken_fetch(self, key, auth, **kw):
        from airtap_sync.core.proc import ProcError, ProcResult

        raise ProcError(ProcResult(("git", "fetch"), 128, "", "fatal: unable to access"))

    monkeypatch.setattr(Repo, "fetch", broken_fetch)
    events = world.sync()
    assert [(e.action, e.outcome) for e in events] == [("获取", Outcome.ERROR)]
    assert world.bases() == {MAIN: c1}


# -- dry run -------------------------------------------------------------------------------


def test_dry_run_plans_without_changing_anything(world: World) -> None:
    c1 = seed_in_sync(world)
    c2 = world.work.commit("c2", parent=c1)
    world.push("a", f"{c2}:refs/heads/main", f"{c1}:refs/heads/new")
    before = (world.refs("a"), world.refs("b"), world.bases())
    events = world.sync(dry_run=True)
    assert sorted(outcomes(events)) == [("创建", Outcome.PLANNED), ("快进", Outcome.PLANNED)]
    assert (world.refs("a"), world.refs("b"), world.bases()) == before
    assert world.sync(dry_run=True) and world.state.get_conflict_refs(world.pair_id) == []


def test_dry_run_reports_conflicts_too(world: World) -> None:
    c1 = seed_in_sync(world)
    a2, b2 = world.work.commit("a2", parent=c1), world.work.commit("b2", parent=c1)
    world.push("a", f"{a2}:refs/heads/main")
    world.push("b", f"{b2}:refs/heads/main")
    events = world.sync(dry_run=True)
    assert sorted(outcomes(events)) == [
        ("冲突", Outcome.CONFLICT),
        ("创建冲突分支", Outcome.PLANNED),
        ("创建冲突分支", Outcome.PLANNED),
    ]
    assert world.conflict_refs("a") == {} and world.state.get_conflict_refs(world.pair_id) == []


# -- ordering ------------------------------------------------------------------------------


def test_first_ref_is_pushed_first(world: World, monkeypatch) -> None:
    c1 = world.work.commit("c1")
    world.push("a", "main", f"{c1}:refs/heads/aaa", f"{c1}:refs/heads/zzz")
    order: list[str] = []
    original = Repo.push

    def recording_push(self, key, auth, updates, **kw):
        order.extend(u.ref for u in updates)
        return original(self, key, auth, updates, **kw)

    monkeypatch.setattr(Repo, "push", recording_push)
    world.sync(first_ref="refs/heads/zzz")
    assert order == ["refs/heads/zzz", "refs/heads/aaa", "refs/heads/main"]
    assert set(world.regular("b")) == {"refs/heads/zzz", "refs/heads/aaa", MAIN}


# -- LFS -------------------------------------------------------------------------------------


def pointer(data: bytes) -> tuple[str, str]:
    oid = hashlib.sha256(data).hexdigest()
    return oid, f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(data)}\n"


def test_lfs_objects_are_transferred_before_the_ref_and_only_the_new_ones(
    world: World, monkeypatch
) -> None:
    c1 = world.work.commit_file("a.bin", pointer(b"one")[1])
    world.push("a", "main")
    world.push("b", "main")
    world.set_base(main=c1)
    d1, d2 = b"first new file", b"second new file"
    world.side_a.lfs[PATH].objects.update(
        {pointer(b"one")[0]: b"one", pointer(d1)[0]: d1, pointer(d2)[0]: d2}
    )
    world.side_b.lfs[PATH].objects.update({pointer(b"one")[0]: b"one"})
    world.work.commit_file("b.bin", pointer(d1)[1])
    c3 = world.work.commit_file("b.bin", pointer(d2)[1])  # the first version is only in history
    world.push("a", f"{c3}:refs/heads/main")

    seen_at_push: list[set[str]] = []
    original = Repo.push

    def recording_push(self, key, auth, updates, **kw):
        seen_at_push.append(set(world.side_b.lfs[PATH].objects))
        return original(self, key, auth, updates, **kw)

    monkeypatch.setattr(Repo, "push", recording_push)
    events = world.sync()
    assert ("传输 LFS 对象", Outcome.OK) in outcomes(events) and ("快进", Outcome.OK) in outcomes(
        events
    )
    assert world.regular("b")[MAIN] == c3
    # both new objects (including the one that exists only in an intermediate commit) arrived first
    assert {pointer(d1)[0], pointer(d2)[0]} <= seen_at_push[0]
    # the object B already had was neither downloaded nor uploaded again
    assert sorted(world.side_a.lfs[PATH].downloads) == sorted([pointer(d1)[0], pointer(d2)[0]])
    assert pointer(b"one")[0] not in world.side_b.lfs[PATH].uploads
    assert world.side_b.lfs_enabled_calls == [PATH]
    assert not list(world.cache.tmp_dir().glob("*"))  # nothing left in the temp dir


def test_without_lfs_pointers_no_lfs_call_is_made(world: World) -> None:
    c1 = seed_in_sync(world)
    c2 = world.work.commit("c2", parent=c1)
    world.push("a", f"{c2}:refs/heads/main")
    world.sync()
    assert world.side_b.lfs_enabled_calls == [] and world.side_a.lfs[PATH].downloads == []


def test_an_lfs_object_missing_at_the_source_blocks_the_ref(world: World) -> None:
    c1 = seed_in_sync(world)
    c2 = world.work.commit_file("x.bin", pointer(b"lost")[1])
    world.push("a", f"{c2}:refs/heads/main")  # the source has the pointer but not the data
    events = world.sync()
    assert [(e.action, e.outcome) for e in events] == [("快进", Outcome.ERROR)]
    assert "不可用" in events[0].detail
    assert world.regular("b")[MAIN] == c1 and world.bases() == {MAIN: c1}


def test_lfs_that_cannot_be_enabled_is_an_error(world: World) -> None:
    seed_in_sync(world)
    c2 = world.work.commit_file("x.bin", pointer(b"data")[1])
    world.side_a.lfs[PATH].objects[pointer(b"data")[0]] = b"data"
    world.side_b.lfs_enable_error = LfsError("lab 端的工程未启用 LFS，且无法开启")
    world.push("a", f"{c2}:refs/heads/main")
    events = world.sync()
    assert events[0].outcome is Outcome.ERROR and "无法开启" in events[0].detail
    assert world.side_b.lfs[PATH].uploads == []


def test_lfs_objects_follow_new_branches_and_conflict_branches(world: World) -> None:
    c1 = seed_in_sync(world)
    data = b"payload"
    oid, text = pointer(data)
    world.side_a.lfs[PATH].objects[oid] = data
    c2 = world.work.commit_file("p.bin", text)
    world.push("a", f"{c2}:refs/heads/newbranch")
    events = world.sync()
    assert ("创建", Outcome.OK) in outcomes(events)
    assert world.side_b.lfs[PATH].objects[oid] == data
    assert c1 in world.regular("b").values()


# -- duration and cache limit --------------------------------------------------------------------


def test_a_slow_project_gets_its_duration_in_the_report(world: World, monkeypatch) -> None:
    from airtap_sync.gitsync import executor

    c1 = seed_in_sync(world)
    c2 = world.work.commit("c2", parent=c1)
    world.push("a", f"{c2}:refs/heads/main")
    monkeypatch.setattr(executor, "SLOW_SECONDS", 0.0)
    events = world.sync()
    (timing,) = [e for e in events if e.action == "耗时"]
    assert timing.outcome is Outcome.OK and "获取" in timing.detail and timing.subject == PATH


def test_fast_projects_and_quick_skips_have_no_duration_event(world: World) -> None:
    c1 = seed_in_sync(world)
    assert world.sync() == []  # quick skip
    c2 = world.work.commit("c2", parent=c1)
    world.push("a", f"{c2}:refs/heads/main")
    assert "耗时" not in [e.action for e in world.sync()]


def test_a_project_larger_than_the_whole_cache_is_allowed_and_reported(tmp_path) -> None:
    w = World(tmp_path, max_cache=1)
    try:
        c1 = seed_in_sync(w)
        c2 = w.work.commit("c2", parent=c1)
        w.push("a", f"{c2}:refs/heads/main")
        events = w.sync()
        assert ("缓存超限", Outcome.OK) in outcomes(events) and ("快进", Outcome.OK) in outcomes(
            events
        )
        assert w.regular("b")[MAIN] == c2  # it still worked
        assert w.cache.repo_path(w.pair_id).exists()  # and the repository was not thrown away
    finally:
        w.close()
