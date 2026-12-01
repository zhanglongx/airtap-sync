"""``baseline``: pair restored projects and record the refs both sides agree on."""

from collections.abc import Iterator

import pytest

from airtap_sync.core.events import Outcome
from airtap_sync.gitsync.cache import remove_tree
from tests.integration.engine_world import EngineWorld, actions, problems


@pytest.fixture
def world(tmp_path) -> Iterator[EngineWorld]:
    w = EngineWorld(tmp_path)
    for g in (w.ga, w.gb):
        g.add_group("g", role=50)
    yield w
    w.close()


def restored_pair(w: EngineWorld, path: str = "g/p"):
    """Two projects as a backup restore leaves them: the same history, but B is a bit older."""
    pa, pb = w.ga.add_project(path), w.gb.add_project(path)
    c1 = w.work.commit("c1")
    c2 = w.work.commit("c2")
    w.push(pa, f"{c2}:refs/heads/main", f"{c1}:refs/heads/same", f"{c1}:refs/heads/only-a")
    w.push(pb, f"{c1}:refs/heads/main", f"{c1}:refs/heads/same", f"{c1}:refs/heads/only-b")
    tag = f"v-{path.replace('/', '-')}"
    w.work.tag(tag)
    w.push(pa, tag)
    w.push(pb, tag)
    return pa, pb, c1, c2


def test_equal_refs_become_the_base_and_the_rest_is_listed(world: EngineWorld) -> None:
    pa, pb, c1, c2 = restored_pair(world)
    events = world.baseline()
    (pair,) = world.state.list_pairs()
    assert (pair.a_id, pair.b_id) == (pa.id, pb.id)
    assert world.state.get_bases(pair.id) == {"refs/heads/same": c1, "refs/tags/v-g-p": c2}
    assert ("建立基准", Outcome.OK) in actions(events)
    different = {e.subject.split()[-1] for e in events if e.action == "基准差异"}
    assert different == {"refs/heads/main", "refs/heads/only-a", "refs/heads/only-b"}
    assert not problems(events)
    # nothing was pushed or created by the baseline itself
    assert world.gb.creations() == [] and "refs/heads/only-a" not in world.refs(pb)


def test_the_first_sync_after_a_baseline_applies_the_no_base_rules(world: EngineWorld) -> None:
    pa, pb, c1, c2 = restored_pair(world)
    world.baseline()
    events = world.run()
    assert problems(events) == [], events
    refs_a, refs_b = world.refs(pa), world.refs(pb)
    assert refs_a == refs_b
    assert refs_b["refs/heads/main"] == c2  # B was behind: fast-forwarded
    assert "refs/heads/only-a" in refs_b and "refs/heads/only-b" in refs_a  # one-sided: copied
    assert world.run() == []


def test_without_a_baseline_a_deletion_would_not_be_recognised(world: EngineWorld) -> None:
    """The reason baseline exists: it lets a later sync tell 'deleted' from 'never existed'."""
    pa, pb, c1, c2 = restored_pair(world)
    world.baseline()
    world.push(pa, ":refs/heads/same")  # deleted on A after the baseline
    events = world.run()
    assert ("删除", Outcome.OK) in actions(events)
    assert "refs/heads/same" not in world.refs(pb)


def test_baseline_is_repeatable_and_leaves_existing_pairs_alone(world: EngineWorld) -> None:
    restored_pair(world)
    world.baseline()
    (pair,) = world.state.list_pairs()
    bases = world.state.get_bases(pair.id)
    events = world.baseline()
    assert [p.id for p in world.state.list_pairs()] == [pair.id]
    assert world.state.get_bases(pair.id) == bases
    assert ("已有", Outcome.SKIPPED) in actions(events)


def test_projects_that_cannot_be_paired_are_only_reported(world: EngineWorld) -> None:
    restored_pair(world, "g/p")
    world.ga.add_project("g/old", archived=True)
    world.gb.add_project("g/old")
    world.ga.add_project("g/lonely")  # exists on A only
    world.ga.add_project("g/readonly")
    world.gb.add_project("g/readonly", role=20)
    world.gb.groups["g"].role = 0
    world.gb.project_at("g/p").role = 50
    events = world.baseline()
    assert [p.a_path for p in world.state.list_pairs()] == ["g/p"]
    shown = {(e.subject, e.action) for e in events}
    assert ("g/old", "跳过") in shown and ("g/lonely", "跳过") in shown
    assert world.gb.creations() == []


def test_baseline_respects_the_project_glob(world: EngineWorld) -> None:
    restored_pair(world, "g/one")
    restored_pair(world, "g/two")
    world.baseline("g/one")
    assert [p.a_path for p in world.state.list_pairs()] == ["g/one"]


def test_unreadable_project_is_an_error_for_that_project_only(world: EngineWorld) -> None:
    restored_pair(world, "g/good")
    restored_pair(world, "g/bad")
    remove_tree(world.gb.project_at("g/bad").bare)
    events = world.baseline()
    errors = [e for e in events if e.outcome is Outcome.ERROR]
    assert len(errors) == 1 and errors[0].subject == "g/bad"
    assert [p.a_path for p in world.state.list_pairs()] == ["g/good"]
