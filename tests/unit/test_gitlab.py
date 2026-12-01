import json
from urllib.parse import parse_qs

import httpx
import pytest

from airtap_sync.gitsync.gitlab import GitLabAuthError, GitLabClient, GitLabError


def project_json(pid: int, path: str, **extra: object) -> dict:
    group, _, name = path.rpartition("/")
    return {
        "id": pid,
        "name": name,
        "path": name,
        "path_with_namespace": path,
        "description": None,
        "default_branch": "master",
        "namespace": {"id": 7, "kind": "group", "full_path": group},
        **extra,
    }


class Recorder:
    """A MockTransport handler that records requests and answers from a script."""

    def __init__(self, *responses: httpx.Response | Exception) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def client(handler: Recorder, **kwargs: object) -> GitLabClient:
    sleeps: list[float] = []
    kwargs.setdefault("sleep", sleeps.append)
    c = GitLabClient(
        "http://gl.example/api/v4", "secret-token", transport=httpx.MockTransport(handler), **kwargs
    )
    c.sleeps = sleeps  # type: ignore[attr-defined]
    return c


def test_token_is_sent_in_the_private_token_header() -> None:
    rec = Recorder(httpx.Response(200, json={"version": "13.1.3-ee"}))
    assert client(rec).version() == "13.1.3-ee"
    assert rec.requests[0].headers["PRIVATE-TOKEN"] == "secret-token"
    assert str(rec.requests[0].url) == "http://gl.example/api/v4/version"


def test_current_user_without_is_admin_is_not_admin() -> None:
    rec = Recorder(
        httpx.Response(200, json={"id": 2, "username": "sync", "can_create_group": True}),
        httpx.Response(200, json={"id": 1, "username": "root", "is_admin": True}),
    )
    c = client(rec)
    user = c.current_user()
    assert (user.is_admin, user.can_create_group, user.can_create_project) == (False, True, False)
    assert c.current_user().is_admin is True


def test_pagination_follows_x_next_page() -> None:
    rec = Recorder(
        httpx.Response(200, json=[project_json(1, "g/a")], headers={"x-next-page": "2"}),
        httpx.Response(200, json=[project_json(2, "g/b")], headers={"x-next-page": "3"}),
        httpx.Response(200, json=[project_json(3, "g/c")], headers={"x-next-page": ""}),
    )
    projects = list(client(rec).list_projects(min_access_level=30, simple=True))
    assert [p.path_with_namespace for p in projects] == ["g/a", "g/b", "g/c"]
    queries = [parse_qs(r.url.query.decode()) for r in rec.requests]
    assert [q["page"] for q in queries] == [["1"], ["2"], ["3"]]
    assert all(q["per_page"] == ["100"] for q in queries)
    assert all(q["min_access_level"] == ["30"] and q["simple"] == ["true"] for q in queries)


def test_unset_filters_are_not_sent_and_booleans_are_lowercase() -> None:
    rec = Recorder(httpx.Response(200, json=[]), httpx.Response(200, json=[]))
    c = client(rec)
    list(c.list_projects())
    list(c.list_projects(archived=False))
    first, second = (parse_qs(r.url.query.decode()) for r in rec.requests)
    assert "min_access_level" not in first and "archived" not in first and "simple" not in first
    assert second["archived"] == ["false"]


def test_project_fields_from_full_and_simple_listings() -> None:
    full = project_json(
        1, "g/a", archived=True, empty_repo=False, lfs_enabled=True, visibility="private"
    )
    simple = project_json(2, "alice/p")
    simple["namespace"] = {"id": 3, "kind": "user", "full_path": "alice"}
    rec = Recorder(httpx.Response(200, json=[full, simple]))
    a, b = client(rec).list_projects()
    assert (a.archived, a.empty_repo, a.lfs_enabled, a.visibility) == (True, False, True, "private")
    assert (b.archived, b.empty_repo, b.lfs_enabled, b.visibility) == (None, None, None, None)
    assert (b.namespace_kind, b.namespace_full_path, b.description) == ("user", "alice", "")


def test_count_projects_uses_x_total() -> None:
    rec = Recorder(httpx.Response(200, json=[project_json(1, "g/a")], headers={"x-total": "886"}))
    assert client(rec).count_projects(min_access_level=30) == 886
    query = parse_qs(rec.requests[0].url.query.decode())
    assert query["per_page"] == ["1"] and query["min_access_level"] == ["30"]


def test_count_projects_falls_back_to_counting() -> None:
    rec = Recorder(
        httpx.Response(200, json=[project_json(1, "g/a")]),  # no x-total header
        httpx.Response(200, json=[project_json(1, "g/a"), project_json(2, "g/b")]),
    )
    assert client(rec).count_projects() == 2


def test_groups_and_lookup_by_path() -> None:
    group = {
        "id": 5,
        "name": "Deep",
        "path": "deep",
        "full_path": "g/sub/deep",
        "parent_id": 4,
        "description": None,
        "visibility": "private",
    }
    rec = Recorder(
        httpx.Response(200, json=[group]),
        httpx.Response(200, json=group),
        httpx.Response(404, json={"message": "404 Group Not Found"}),
    )
    c = client(rec)
    assert [g.full_path for g in c.list_groups(min_access_level=40)] == ["g/sub/deep"]
    found = c.get_group("g/sub/deep")
    assert found is not None and found.parent_id == 4 and found.description == ""
    assert rec.requests[1].url.raw_path == b"/api/v4/groups/g%2Fsub%2Fdeep"
    assert c.get_group("nope") is None


def test_get_project_by_id_and_by_path() -> None:
    rec = Recorder(
        httpx.Response(200, json=project_json(9, "g/p")),
        httpx.Response(200, json=project_json(9, "g/p")),
        httpx.Response(404, json={"message": "404 Project Not Found"}),
    )
    c = client(rec)
    assert c.get_project(9) is not None
    assert c.get_project("g/p") is not None
    assert rec.requests[0].url.raw_path == b"/api/v4/projects/9"
    assert rec.requests[1].url.raw_path == b"/api/v4/projects/g%2Fp"
    assert c.get_project(404) is None


def test_create_group_and_project_send_form_data() -> None:
    group = {"id": 5, "name": "G", "path": "g", "full_path": "g", "parent_id": None}
    rec = Recorder(
        httpx.Response(201, json=group), httpx.Response(201, json=project_json(9, "g/p"))
    )
    c = client(rec)
    c.create_group("G", "g", description="d", visibility="internal")
    c.create_project("p", "p", 5, description="desc", lfs_enabled=True)
    g_req, p_req = rec.requests
    assert g_req.method == "POST" and parse_qs(g_req.content.decode()) == {
        "name": ["G"],
        "path": ["g"],
        "description": ["d"],
        "visibility": ["internal"],
    }
    form = parse_qs(p_req.content.decode())
    assert form["namespace_id"] == ["5"] and form["lfs_enabled"] == ["true"]
    assert form["visibility"] == ["private"]


def test_create_subgroup_sends_parent_id() -> None:
    group = {"id": 6, "name": "S", "path": "s", "full_path": "g/s", "parent_id": 5}
    rec = Recorder(httpx.Response(201, json=group))
    client(rec).create_group("S", "s", parent_id=5)
    assert parse_qs(rec.requests[0].content.decode())["parent_id"] == ["5"]


def test_put_helpers() -> None:
    rec = Recorder(httpx.Response(200, json={}), httpx.Response(200, json={}))
    c = client(rec)
    c.set_lfs_enabled(9, False)
    c.set_default_branch(9, "dev")
    assert [r.method for r in rec.requests] == ["PUT", "PUT"]
    assert parse_qs(rec.requests[0].content.decode()) == {"lfs_enabled": ["false"]}
    assert parse_qs(rec.requests[1].content.decode()) == {"default_branch": ["dev"]}


def test_error_details_are_extracted() -> None:
    rec = Recorder(
        httpx.Response(400, json={"message": {"namespace": ["is not valid"]}}),
        httpx.Response(403, json={"message": "403 Forbidden"}),
        httpx.Response(400, text="<html>gateway</html>"),
    )
    c = client(rec)
    with pytest.raises(GitLabError, match="namespace") as exc:
        c.create_project("p", "p", 1)
    assert exc.value.status == 400
    with pytest.raises(GitLabError, match="403 Forbidden"):
        c.create_group("g", "g")
    with pytest.raises(GitLabError, match="gateway"):
        c.create_group("g", "g")


def test_401_is_an_auth_error_and_not_retried() -> None:
    rec = Recorder(httpx.Response(401, json={"message": "401 Unauthorized"}))
    with pytest.raises(GitLabAuthError) as exc:
        client(rec).current_user()
    assert exc.value.status == 401 and len(rec.requests) == 1


def test_error_message_never_contains_the_token() -> None:
    rec = Recorder(httpx.Response(401, json={"message": "401 Unauthorized"}))
    with pytest.raises(GitLabError) as exc:
        client(rec).version()
    assert "secret-token" not in str(exc.value)


def test_get_is_retried_on_5xx_and_network_errors_with_backoff() -> None:
    rec = Recorder(
        httpx.Response(502, text="GitLab is not responding"),
        httpx.ConnectError("refused"),
        httpx.Response(429, headers={"Retry-After": "7"}),
        httpx.Response(200, json={"version": "13.1.3-ee"}),
    )
    c = client(rec, retries=3)
    assert c.version() == "13.1.3-ee"
    assert len(rec.requests) == 4
    assert c.sleeps == [0.5, 1.0, 7.0]  # type: ignore[attr-defined]


def test_retries_are_bounded() -> None:
    rec = Recorder(*[httpx.Response(503)] * 3)
    with pytest.raises(GitLabError) as exc:
        client(rec, retries=2).version()
    assert exc.value.status == 503 and len(rec.requests) == 3


def test_network_error_after_retries_becomes_gitlab_error() -> None:
    rec = Recorder(httpx.ReadTimeout("slow"), httpx.ReadTimeout("slow"))
    with pytest.raises(GitLabError, match="网络错误") as exc:
        client(rec, retries=1).version()
    assert exc.value.status is None


def test_post_is_never_retried() -> None:
    rec = Recorder(httpx.Response(502, text="bad gateway"), httpx.Response(201, json={}))
    with pytest.raises(GitLabError) as exc:
        client(rec, retries=3).create_group("g", "g")
    assert exc.value.status == 502 and len(rec.requests) == 1
    rec = Recorder(httpx.ReadTimeout("lost response"), httpx.Response(201, json={}))
    with pytest.raises(GitLabError):
        client(rec, retries=3).create_group("g", "g")
    assert len(rec.requests) == 1


def test_json_body_is_parsed_not_assumed() -> None:
    rec = Recorder(httpx.Response(200, content=json.dumps({"version": "1"}).encode()))
    assert client(rec).version() == "1"


def test_find_user_by_name() -> None:
    rec = Recorder(httpx.Response(200, json=[{"id": 1001}]), httpx.Response(200, json=[]))
    c = client(rec)
    assert c.find_user("alice") == 1001
    assert c.find_user("nobody") is None
    assert parse_qs(rec.requests[0].url.query.decode()) == {"username": ["alice"]}


def test_create_project_in_another_users_namespace_goes_through_the_user_endpoint() -> None:
    rec = Recorder(httpx.Response(201, json=project_json(7, "alice/p")))
    project = client(rec).create_project_for_user(
        1001, "p", "p", description="d", visibility="private", lfs_enabled=True
    )
    request = rec.requests[0]
    assert request.method == "POST" and request.url.path == "/api/v4/projects/user/1001"
    assert parse_qs(request.content.decode()) == {
        "name": ["p"], "path": ["p"], "description": ["d"], "visibility": ["private"],
        "lfs_enabled": ["true"],
    }  # fmt: skip
    assert project.id == 7


def test_a_project_in_the_accounts_own_namespace_is_created_without_namespace_id() -> None:
    rec = Recorder(httpx.Response(201, json=project_json(8, "sync/own")))
    client(rec).create_project("own", "own", None)
    assert "namespace_id" not in parse_qs(rec.requests[0].content.decode())


def test_list_groups_can_ask_for_all_available() -> None:
    rec = Recorder(httpx.Response(200, json=[]))
    list(client(rec).list_groups(all_available=True))
    assert parse_qs(rec.requests[0].url.query.decode())["all_available"] == ["true"]
