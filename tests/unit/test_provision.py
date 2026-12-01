"""Failure and fallback paths of creating a project's counterpart (the happy path: test_engine)."""

from pathlib import Path

import pytest

from airtap_sync.gitsync.gitlab import GitLabError
from airtap_sync.gitsync.project_planner import CreateSpec, ProjectView
from airtap_sync.gitsync.provision import ProvisionError, describe, provision
from tests.fakes import FakeApiSide, FakeGitLab


def view(project_id: int, path: str, *, personal: bool = False) -> ProjectView:
    namespace = path.rpartition("/")[0]
    return ProjectView(project_id, path, namespace, "main", False, personal, True)


@pytest.fixture
def sides(tmp_path: Path) -> tuple[FakeApiSide, FakeApiSide]:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    return (
        FakeApiSide("a", "office", FakeGitLab(tmp_path / "a")),
        FakeApiSide("b", "lab", FakeGitLab(tmp_path / "b")),
    )


def spec_for(project: ProjectView, target: str = "b", missing: tuple[str, ...] = ()) -> CreateSpec:
    return CreateSpec(target, project, project.namespace, missing)


def test_the_result_is_described_for_the_report(sides) -> None:
    source, target = sides
    source.client.add_group("team", role=50)
    source.client.add_group("team/sub", role=50)
    src = source.client.add_project("team/sub/app")
    result = provision(
        spec_for(view(src.id, "team/sub/app"), missing=("team", "team/sub")), source, target
    )
    assert result.created_groups == ("team", "team/sub")
    assert describe(result) == "群组 team；群组 team/sub；工程 team/sub/app"


def test_a_source_project_that_vanished_is_reported(sides) -> None:
    source, target = sides
    with pytest.raises(ProvisionError, match="已不存在"):
        provision(spec_for(view(999, "team/gone")), source, target)


def test_a_parent_group_the_account_cannot_see_is_reported(sides) -> None:
    source, target = sides
    source.client.add_group("team", role=50)
    source.client.add_group("team/sub", role=50)
    src = source.client.add_project("team/sub/app")
    # the planner believed "team" exists on the target, but the account cannot see it any more
    with pytest.raises(ProvisionError, match="群组 team 不可见"):
        provision(spec_for(view(src.id, "team/sub/app"), missing=("team/sub",)), source, target)


def test_other_api_failures_carry_the_servers_reason(sides) -> None:
    source, target = sides
    source.client.add_group("team", role=50)
    src = source.client.add_project("team/app")
    target.client.add_group("team", role=20)  # Reporter: creating the project is refused
    with pytest.raises(ProvisionError, match="在 lab 端创建工程 team/app 失败.*namespace"):
        provision(spec_for(view(src.id, "team/app")), source, target)


def test_a_group_is_created_with_the_parents_visibility_when_its_own_is_not_allowed(sides) -> None:
    source, target = sides
    source.client.add_group("team", role=50, visibility="public")
    source.client.add_group("team/sub", role=50, visibility="public")
    src = source.client.add_project("team/sub/app", visibility="public")
    target.client.add_group("team", role=40, visibility="private")
    result = provision(
        spec_for(view(src.id, "team/sub/app"), missing=("team/sub",)), source, target
    )
    assert target.client.groups["team/sub"].visibility == "private"
    assert any("群组 team/sub 的可见性 public 不被允许" in n for n in result.notes)
    assert result.project.visibility == "private"  # the project follows its group


def test_a_taken_path_that_cannot_be_seen_is_explained(sides) -> None:
    source, target = sides
    source.client.add_group("team", role=50)
    src = source.client.add_project("team/app")
    target.client.add_group("team", role=50)
    target.client.hidden_paths.add("team/app")
    with pytest.raises(ProvisionError, match="同步账号看不到它"):
        provision(spec_for(view(src.id, "team/app")), source, target)


def test_an_administrator_needs_the_owner_of_a_personal_namespace_to_exist(sides) -> None:
    source, target = sides
    target.client.admin = True
    src = source.client.add_project("nobody/p", personal=True, owner="nobody", role=30)
    with pytest.raises(ProvisionError, match="没有用户 nobody"):
        provision(spec_for(view(src.id, "nobody/p", personal=True)), source, target)


def test_a_non_administrator_cannot_create_in_somebody_elses_namespace(sides) -> None:
    source, target = sides
    src = source.client.add_project("alice/p", personal=True, owner="alice", role=30)
    # the fake's find_user knows alice, but only administrators may create for her
    with pytest.raises(ProvisionError, match="403"):
        provision(spec_for(view(src.id, "alice/p", personal=True)), source, target)


def test_the_original_api_error_is_chained(sides) -> None:
    source, target = sides
    source.client.add_group("team", role=50)
    src = source.client.add_project("team/app")
    target.client.add_group("team", role=20)
    with pytest.raises(ProvisionError) as info:
        provision(spec_for(view(src.id, "team/app")), source, target)
    assert isinstance(info.value.__cause__, GitLabError)
