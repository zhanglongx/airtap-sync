"""Test doubles for the Side interface: local bare repositories and an in-memory LFS store."""

import subprocess
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from airtap_sync.gitsync.git import GitAuth
from airtap_sync.gitsync.gitlab import GitLabError, Group, Project, User
from airtap_sync.gitsync.lfs import LfsError
from airtap_sync.gitsync.side import RemoteProject


class FakeLfs:
    """In-memory LFS storage of one project that records what happens to it."""

    def __init__(self, objects: Mapping[str, bytes] | None = None) -> None:
        self.objects: dict[str, bytes] = dict(objects or {})
        self.downloads: list[str] = []
        self.uploads: list[str] = []

    def missing(self, objects: Mapping[str, int]) -> set[str]:
        return {oid for oid in objects if oid not in self.objects}

    def download(self, oid: str, size: int, dest: Path) -> None:
        self.downloads.append(oid)
        if oid not in self.objects:
            raise LfsError(f"LFS 对象 {oid[:12]} 在源端不可用：Object does not exist")
        dest.write_bytes(self.objects[oid])

    def upload(self, oid: str, size: int, path: Path) -> None:
        self.uploads.append(oid)
        self.objects[oid] = path.read_bytes()


class FakeSide:
    """A side whose projects are local bare repositories (``file://`` remotes)."""

    def __init__(self, key: str, name: str) -> None:
        self.key = key
        self.name = name
        self.auth = GitAuth("not-a-real-token")
        self.repos: dict[str, Path] = {}  # path_with_namespace -> bare repository
        self.lfs: dict[str, FakeLfs] = {}
        self.lfs_enabled_calls: list[str] = []
        self.lfs_enable_error: LfsError | None = None

    def add_project(self, path: str, bare: Path) -> None:
        self.repos[path] = bare
        self.lfs[path] = FakeLfs()

    def repo_url(self, path_with_namespace: str) -> str:
        return self.repos[path_with_namespace].as_uri()

    def lfs_endpoint(self, project: RemoteProject) -> FakeLfs:
        return self.lfs[project.path]

    def ensure_lfs_enabled(self, project: RemoteProject) -> None:
        self.lfs_enabled_calls.append(project.path)
        if self.lfs_enable_error is not None:
            raise self.lfs_enable_error


# -- an in-memory GitLab ---------------------------------------------------------------------

_VISIBILITY_RANK = {"private": 0, "internal": 1, "public": 2}


@dataclass
class FGroup:
    id: int
    name: str
    path: str
    full_path: str
    description: str = ""
    visibility: str = "private"
    parent_id: int | None = None
    role: int = 0  # the sync account's effective role (0 = not a member)
    public: bool = False  # visible to everybody


@dataclass
class FProject:
    id: int
    name: str
    path: str
    path_with_namespace: str
    namespace_id: int
    namespace_kind: str  # "group" or "user"
    namespace_full_path: str
    bare: Path
    description: str = ""
    visibility: str = "private"
    archived: bool = False
    lfs_enabled: bool = True
    default_branch: str | None = None
    role: int = 0  # explicit role on the project itself
    owner: str = ""  # for personal namespaces: the user the namespace belongs to


class FakeGitLab:
    """Just enough of GitLab 13.1 (permissions, creation rules) for the engine tests.

    It implements the same methods as ``GitLabClient`` and records every call in ``calls``.
    Projects are backed by local bare repositories.
    """

    def __init__(
        self,
        root: Path,
        *,
        username: str = "sync",
        admin: bool = False,
        can_create_group: bool = True,
    ) -> None:
        self.root = root
        self.username = username
        self.admin = admin
        self.can_create_group = can_create_group
        self.groups: dict[str, FGroup] = {}
        self.projects: dict[int, FProject] = {}
        self.hidden_paths: set[str] = set()  # paths that are taken but invisible to the account
        self.lfs: dict[int, FakeLfs] = {}
        self.calls: list[tuple] = []
        self.on_project_created: Callable[[FProject], None] | None = None
        self._ids = 100

    def _next_id(self) -> int:
        self._ids += 1
        return self._ids

    # -- set-up helpers ----------------------------------------------------------------

    def add_group(
        self,
        full_path: str,
        role: int = 0,
        visibility: str = "private",
        description: str = "",
        public: bool = False,
    ) -> FGroup:
        key = full_path.lower()
        if key in self.groups:
            return self.groups[key]
        parent_path, _, path = full_path.rpartition("/")
        parent = (
            self.add_group(parent_path, role, visibility, public=public) if parent_path else None
        )
        group = FGroup(
            self._next_id(),
            path,
            path,
            full_path,
            description,
            visibility,
            parent.id if parent else None,
            role,
            public,
        )
        self.groups[key] = group
        return group

    def add_project(
        self,
        path_with_namespace: str,
        *,
        role: int | None = None,
        personal: bool = False,
        owner: str | None = None,
        archived: bool = False,
        visibility: str = "private",
        default_branch: str | None = "main",
        description: str = "",
        lfs_enabled: bool = True,
    ) -> FProject:
        namespace, _, path = path_with_namespace.rpartition("/")
        pid = self._next_id()
        bare = self.root / f"{self.username}-{pid}.git"
        subprocess.run(["git", "init", "--bare", "--quiet", "-b", "main", str(bare)], check=True)
        if personal:
            ns_id, kind, owner_name = 9000 + pid, "user", owner or namespace
            explicit = role if role is not None else (50 if owner_name == self.username else 0)
        else:
            group = self.groups[namespace.lower()]
            ns_id, kind, owner_name = group.id, "group", ""
            explicit = role if role is not None else 0
        project = FProject(
            pid,
            path,
            path,
            path_with_namespace,
            ns_id,
            kind,
            namespace,
            bare,
            description,
            visibility,
            archived,
            lfs_enabled,
            default_branch,
            explicit,
            owner_name,
        )
        self.projects[pid] = project
        self.lfs[pid] = FakeLfs()
        return project

    def project_at(self, path: str) -> FProject | None:
        return next(
            (p for p in self.projects.values() if p.path_with_namespace.lower() == path.lower()),
            None,
        )

    # -- derived data ----------------------------------------------------------------------

    def _role(self, p: FProject) -> int:
        group = (
            self.groups.get(p.namespace_full_path.lower()) if p.namespace_kind == "group" else None
        )
        return max(p.role, group.role if group else 0)

    def _visible(self, p: FProject) -> bool:
        return self.admin or self._role(p) > 0 or p.visibility == "public"

    def _to_project(self, p: FProject, simple: bool = False) -> Project:
        return Project(
            id=p.id,
            name=p.name,
            path=p.path,
            path_with_namespace=p.path_with_namespace,
            description=p.description,
            default_branch=p.default_branch,
            namespace_id=p.namespace_id,
            namespace_kind=p.namespace_kind,
            namespace_full_path=p.namespace_full_path,
            visibility=None if simple else p.visibility,
            archived=None if simple else p.archived,
            empty_repo=None if simple else False,
            lfs_enabled=None if simple else p.lfs_enabled,
        )

    def _to_group(self, g: FGroup) -> Group:
        return Group(g.id, g.name, g.path, g.full_path, g.description, g.visibility, g.parent_id)

    # -- the GitLabClient interface -----------------------------------------------------------

    def current_user(self) -> User:
        self.calls.append(("current_user",))
        return User(2, self.username, self.admin, self.can_create_group, True)

    def list_projects(
        self,
        *,
        min_access_level: int | None = None,
        simple: bool = False,
        archived: bool | None = None,
    ) -> Iterator[Project]:
        self.calls.append(("list_projects", min_access_level, simple, archived))
        for p in sorted(self.projects.values(), key=lambda p: p.id):
            if not self._visible(p):
                continue
            if archived is not None and p.archived != archived:
                continue
            if min_access_level is not None:
                if (
                    self.admin
                ):  # GitLab quirk: an admin's filter hides other users' personal projects
                    if p.namespace_kind == "user" and p.owner != self.username:
                        continue
                elif self._role(p) < min_access_level:
                    continue
            yield self._to_project(p, simple)

    def list_groups(
        self, *, min_access_level: int | None = None, all_available: bool | None = None
    ) -> Iterator[Group]:
        self.calls.append(("list_groups", min_access_level, all_available))
        for g in sorted(self.groups.values(), key=lambda g: g.id):
            visible = self.admin or g.role > 0 or (all_available and g.public)
            if not visible:
                continue
            if min_access_level is not None and not self.admin and g.role < min_access_level:
                continue
            yield self._to_group(g)

    def get_group(self, full_path: str) -> Group | None:
        self.calls.append(("get_group", full_path))
        g = self.groups.get(full_path.lower())
        if g is None or not (self.admin or g.role > 0 or g.public):
            return None
        return self._to_group(g)

    def get_project(self, project: int | str) -> Project | None:
        self.calls.append(("get_project", project))
        p = self.projects.get(project) if isinstance(project, int) else self.project_at(project)
        return self._to_project(p) if p is not None and self._visible(p) else None

    def create_group(
        self,
        name: str,
        path: str,
        *,
        parent_id: int | None = None,
        description: str = "",
        visibility: str = "private",
    ) -> Group:
        self.calls.append(("create_group", name, path, parent_id, description, visibility))
        parent = next((g for g in self.groups.values() if g.id == parent_id), None)
        if parent_id is not None and (parent is None or parent.role < 40 and not self.admin):
            raise GitLabError(403, "POST", "groups", "403 Forbidden")
        if parent_id is None and not (self.can_create_group or self.admin):
            raise GitLabError(403, "POST", "groups", "403 Forbidden")
        full = f"{parent.full_path}/{path}" if parent else path
        if full.lower() in self.groups or full.lower() in self.hidden_paths:
            raise GitLabError(
                400, "POST", "groups", 'Failed to save group {:path=>["has already been taken"]}'
            )
        if parent and _VISIBILITY_RANK[visibility] > _VISIBILITY_RANK[parent.visibility]:
            raise GitLabError(
                400, "POST", "groups", "Visibility level is not allowed by the parent group"
            )
        group = FGroup(
            self._next_id(),
            name,
            path,
            full,
            description,
            visibility,
            parent.id if parent else None,
            50,
        )
        self.groups[full.lower()] = group
        return self._to_group(group)

    def _make_project(
        self,
        name: str,
        path: str,
        namespace: str,
        group: FGroup | None,
        kind: str,
        description: str,
        visibility: str,
        lfs_enabled: bool,
        owner: str,
    ) -> Project:
        full = f"{namespace}/{path}"
        if full.lower() in self.hidden_paths or self.project_at(full) is not None:
            raise GitLabError(400, "POST", "projects", '{"path": ["has already been taken"]}')
        if group and _VISIBILITY_RANK[visibility] > _VISIBILITY_RANK[group.visibility]:
            raise GitLabError(
                400,
                "POST",
                "projects",
                "Visibility level is not allowed since the group has a lower visibility",
            )
        project = self.add_project(
            full,
            personal=kind == "user",
            owner=owner,
            visibility=visibility,
            default_branch=None,
            description=description,
            lfs_enabled=lfs_enabled,
            role=50 if kind == "user" else None,
        )
        project.name = name
        if self.on_project_created:
            self.on_project_created(project)
        return self._to_project(project)

    def create_project(
        self,
        name: str,
        path: str,
        namespace_id: int | None,
        *,
        description: str = "",
        visibility: str = "private",
        lfs_enabled: bool = True,
    ) -> Project:
        self.calls.append(
            ("create_project", name, path, namespace_id, description, visibility, lfs_enabled)
        )
        if namespace_id is None:  # the account's own namespace
            return self._make_project(
                name,
                path,
                self.username,
                None,
                "user",
                description,
                visibility,
                lfs_enabled,
                self.username,
            )
        group = next((g for g in self.groups.values() if g.id == namespace_id), None)
        if group is None or group.role < 30 and not self.admin:
            raise GitLabError(400, "POST", "projects", "{'namespace': ['is not valid']}")
        return self._make_project(
            name, path, group.full_path, group, "group", description, visibility, lfs_enabled, ""
        )

    def create_project_for_user(
        self,
        user_id: int,
        name: str,
        path: str,
        *,
        description: str = "",
        visibility: str = "private",
        lfs_enabled: bool = True,
    ) -> Project:
        self.calls.append(("create_project_for_user", user_id, name, path))
        if not self.admin:
            raise GitLabError(403, "POST", "projects/user", "403 Forbidden")
        owner = {1001: "alice"}.get(user_id, "someone")
        return self._make_project(
            name, path, owner, None, "user", description, visibility, lfs_enabled, owner
        )

    def find_user(self, username: str) -> int | None:
        self.calls.append(("find_user", username))
        return {"alice": 1001}.get(username)

    def set_lfs_enabled(self, project_id: int, enabled: bool) -> None:
        self.calls.append(("set_lfs_enabled", project_id, enabled))
        self.projects[project_id].lfs_enabled = enabled

    def set_default_branch(self, project_id: int, branch: str) -> None:
        self.calls.append(("set_default_branch", project_id, branch))
        self.projects[project_id].default_branch = branch

    def creations(self) -> list[tuple]:
        return [c for c in self.calls if c[0].startswith("create_")]


class FakeApiSide:
    """A side backed by a ``FakeGitLab``: repositories are its projects' bare repositories."""

    def __init__(self, key: str, name: str, gitlab: FakeGitLab) -> None:
        self.key = key
        self.name = name
        self.auth = GitAuth("not-a-real-token")
        self.client = gitlab

    def repo_url(self, path_with_namespace: str) -> str:
        project = self.client.project_at(path_with_namespace)
        if project is None:
            raise FileNotFoundError(f"no such project: {path_with_namespace}")
        return project.bare.as_uri()

    def lfs_endpoint(self, project: RemoteProject) -> FakeLfs:
        return self.client.lfs[project.id]

    def ensure_lfs_enabled(self, project: RemoteProject) -> None:
        if not self.client.projects[project.id].lfs_enabled:
            self.client.set_lfs_enabled(project.id, True)
