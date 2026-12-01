"""Seed the two test GitLab instances with a permission-testing topology.

Usage: python scripts/seed_test_gitlab.py [--creds gitlab-test] [--tokens-out sync-tokens-test.json]

The credentials file has one instance per line: ``<name> <api url> <admin token>``.
Everything is created through the admin token and the script is idempotent. It also
creates the non-admin sync account ``airtap-sync`` (the account the real program will
run as) and writes its impersonation tokens to ``--tokens-out`` (GitLab 13.1 has no
admin API for plain personal access tokens).

Topology (sync account role in brackets):
  g-maint [maintainer] / sub / deep, projects p1, sub/p2, sub/deep/p3, empty, archived
  g-dev [developer], g-report [reporter], g-owner [owner]
  g-hidden [none]: p1 (shared to g-dev as maintainer), shared (direct developer), nope
  g-public [none, public group], alice/personal (direct developer)
"""

import argparse
import json
from pathlib import Path

import httpx

SYNC_USER = "airtap-sync"
PASSWORD = "Sync-Pass-12345!"  # test instances only
LEVEL = {"guest": 10, "reporter": 20, "developer": 30, "maintainer": 40, "owner": 50}


class Api:
    def __init__(self, base: str, token: str) -> None:
        self.http = httpx.Client(
            base_url=base, headers={"PRIVATE-TOKEN": token}, timeout=180, trust_env=False
        )

    def get(self, path: str, **params: object) -> httpx.Response:
        return self.http.get(path, params=params)

    def post(self, path: str, **data: object) -> httpx.Response:
        return self.http.post(path, data=data)

    def delete(self, path: str) -> httpx.Response:
        return self.http.delete(path)


def quote(path: str) -> str:
    return path.replace("/", "%2F")


def ensure_user(api: Api, username: str) -> int:
    found = api.get("/users", username=username).json()
    if found:
        return found[0]["id"]
    resp = api.post(
        "/users",
        email=f"{username}@example.test",
        username=username,
        name=username.title(),
        password=PASSWORD,
        skip_confirmation="true",
        projects_limit=100,
    )
    resp.raise_for_status()
    return resp.json()["id"]


def fresh_impersonation_token(api: Api, user_id: int) -> str:
    for old in api.get(f"/users/{user_id}/impersonation_tokens").json():
        api.delete(f"/users/{user_id}/impersonation_tokens/{old['id']}")
    resp = api.post(f"/users/{user_id}/impersonation_tokens", name="sync", **{"scopes[]": "api"})
    resp.raise_for_status()
    return resp.json()["token"]


def ensure_group(api: Api, path: str, parent: dict | None = None, visibility: str = "private"):
    full = path if parent is None else f"{parent['full_path']}/{path}"
    resp = api.get(f"/groups/{quote(full)}")
    if resp.status_code == 200:
        return resp.json()
    data: dict[str, object] = {"name": path, "path": path, "visibility": visibility}
    if parent:
        data["parent_id"] = parent["id"]
    resp = api.post("/groups", **data)
    resp.raise_for_status()
    return resp.json()


def add_member(api: Api, kind: str, object_id: int, user_id: int, role: str) -> None:
    resp = api.post(f"/{kind}/{object_id}/members", user_id=user_id, access_level=LEVEL[role])
    if resp.status_code not in (201, 409):  # 409: already a member
        resp.raise_for_status()


def ensure_project(api: Api, group: dict, path: str, visibility="private", readme=True) -> dict:
    resp = api.get(f"/projects/{quote(group['full_path'] + '/' + path)}")
    if resp.status_code == 200:
        return resp.json()
    resp = api.post(
        "/projects",
        name=path,
        path=path,
        namespace_id=group["id"],
        visibility=visibility,
        initialize_with_readme="true" if readme else "false",
    )
    resp.raise_for_status()
    return resp.json()


def seed(api: Api, sync_id: int) -> None:
    alice = ensure_user(api, "alice")

    maint = ensure_group(api, "g-maint")
    add_member(api, "groups", maint["id"], sync_id, "maintainer")
    sub = ensure_group(api, "sub", maint)
    deep = ensure_group(api, "deep", sub)
    ensure_project(api, maint, "p1")
    ensure_project(api, sub, "p2")
    ensure_project(api, deep, "p3")
    ensure_project(api, maint, "empty", readme=False)
    archived = ensure_project(api, maint, "archived")
    api.post(f"/projects/{archived['id']}/archive")

    dev = ensure_group(api, "g-dev")
    add_member(api, "groups", dev["id"], sync_id, "developer")
    ensure_project(api, dev, "p1")

    report = ensure_group(api, "g-report")
    add_member(api, "groups", report["id"], sync_id, "reporter")
    ensure_project(api, report, "p1")

    owner = ensure_group(api, "g-owner")
    add_member(api, "groups", owner["id"], sync_id, "owner")
    ensure_project(api, owner, "p1")

    hidden = ensure_group(api, "g-hidden")
    shared_via_group = ensure_project(api, hidden, "p1")
    direct = ensure_project(api, hidden, "shared")
    ensure_project(api, hidden, "nope")
    add_member(api, "projects", direct["id"], sync_id, "developer")
    api.post(
        f"/projects/{shared_via_group['id']}/share",
        group_id=dev["id"],
        group_access=LEVEL["maintainer"],
    )

    public = ensure_group(api, "g-public", visibility="public")
    ensure_project(api, public, "p1", visibility="public")

    resp = api.get(f"/projects/{quote('alice/personal')}")
    if resp.status_code != 200:
        resp = api.post(
            f"/projects/user/{alice}",
            name="personal",
            path="personal",
            visibility="private",
            initialize_with_readme="true",
        )
        resp.raise_for_status()
    add_member(api, "projects", resp.json()["id"], sync_id, "developer")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--creds", type=Path, default=Path("gitlab-test"))
    parser.add_argument("--tokens-out", type=Path, default=Path("sync-tokens-test.json"))
    args = parser.parse_args()

    tokens: dict[str, str] = {}
    for line in args.creds.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) != 3 or not parts[0].startswith("gitlab-test"):
            continue
        name, url, admin_token = parts
        api = Api(url, admin_token)
        sync_id = ensure_user(api, SYNC_USER)
        tokens[name] = fresh_impersonation_token(api, sync_id)
        seed(api, sync_id)
        print(f"{name}: seeded")
    args.tokens_out.write_text(json.dumps(tokens, indent=2), encoding="utf-8")
    print(f"sync account tokens written to {args.tokens_out}")


if __name__ == "__main__":
    main()
