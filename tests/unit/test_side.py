import json

import httpx
import pytest

from airtap_sync.core.config import NetworkConfig, SideConfig
from airtap_sync.gitsync.gitlab import GitLabClient
from airtap_sync.gitsync.lfs import LfsClient, LfsError
from airtap_sync.gitsync.side import GitLabSide, RemoteProject

PROJECT = RemoteProject(7, "team/app")


def project_json(**extra: object) -> dict:
    return {
        "id": 7,
        "name": "app",
        "path": "app",
        "path_with_namespace": "team/app",
        "namespace": {"id": 1, "kind": "group", "full_path": "team"},
        **extra,
    }


def make_side(handler) -> GitLabSide:
    config = SideConfig("a", "office", "http://gl.example", "secret", "http://proxy:3128")
    side = GitLabSide(config, NetworkConfig(git_low_speed_limit=500, git_low_speed_time=20))
    side.client.close()
    side.client = GitLabClient(config.api_url, config.token, transport=httpx.MockTransport(handler))
    return side


def test_identity_urls_and_git_settings_come_from_the_config() -> None:
    side = make_side(lambda r: httpx.Response(200, json={}))
    assert (side.key, side.name) == ("a", "office")
    assert side.repo_url("team/app") == "http://gl.example/team/app.git"
    env = side.auth.env()
    assert env["GIT_CONFIG_VALUE_" + str(int(env["GIT_CONFIG_COUNT"]) - 1)] == "http://proxy:3128"
    assert side.auth.low_speed_limit == 500 and side.auth.low_speed_time == 20
    side.close()


def test_lfs_endpoint_is_the_projects_lfs_api() -> None:
    side = make_side(lambda r: httpx.Response(200, json={}))
    endpoint = side.lfs_endpoint(PROJECT)
    assert isinstance(endpoint, LfsClient)
    assert endpoint._base == "http://gl.example/team/app.git/info/lfs"


def test_lfs_is_switched_on_when_the_project_has_it_off() -> None:
    seen: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.content.decode()))
        if request.method == "GET":
            return httpx.Response(200, json=project_json(lfs_enabled=False))
        return httpx.Response(200, json=project_json(lfs_enabled=True))

    make_side(handler).ensure_lfs_enabled(PROJECT)
    assert seen[0][:2] == ("GET", "/api/v4/projects/7")
    assert seen[1][:2] == ("PUT", "/api/v4/projects/7") and "lfs_enabled=true" in seen[1][2]


def test_nothing_is_changed_when_lfs_is_already_on() -> None:
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        return httpx.Response(200, json=project_json(lfs_enabled=True))

    make_side(handler).ensure_lfs_enabled(PROJECT)
    assert methods == ["GET"]


def test_a_vanished_project_is_an_lfs_error() -> None:
    side = make_side(lambda r: httpx.Response(404, json={"message": "404 Project Not Found"}))
    with pytest.raises(LfsError, match="找不到工程 team/app"):
        side.ensure_lfs_enabled(PROJECT)


def test_failing_to_switch_lfs_on_explains_why() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=project_json(lfs_enabled=False))
        return httpx.Response(403, json={"message": "403 Forbidden"})

    with pytest.raises(LfsError, match="未启用 LFS，且无法开启.*403"):
        make_side(handler).ensure_lfs_enabled(PROJECT)


def test_the_token_is_only_sent_as_a_header() -> None:
    tokens: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        tokens.append(request.headers["PRIVATE-TOKEN"])
        assert "secret" not in str(request.url) and "secret" not in json.dumps(
            request.content.decode()
        )
        return httpx.Response(200, json=project_json(lfs_enabled=True))

    make_side(handler).ensure_lfs_enabled(PROJECT)
    assert tokens == ["secret"]
