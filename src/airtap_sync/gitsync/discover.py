"""Discovery: what can the sync account see and do on one side (input of the project planner).

Permissions are decided by the server (``min_access_level``), never by the ``permissions``
field of a project, which misses inherited roles. An administrator token is treated as able
to write everywhere and must not use ``min_access_level`` (it would hide other users' personal
projects).
"""

from collections.abc import Iterator
from typing import Protocol

from airtap_sync.gitsync.gitlab import Group, Project, User
from airtap_sync.gitsync.project_planner import ProjectView, SideProjects

WRITE_LEVEL = 30  # Developer: may push to non-protected branches
MAINTAINER_LEVEL = 40  # Maintainer: may create subgroups and the first (default) branch


class ApiClient(Protocol):
    """The part of the GitLab client that discovery needs."""

    def current_user(self) -> User: ...

    def list_projects(
        self,
        *,
        min_access_level: int | None = None,
        simple: bool = False,
        archived: bool | None = None,
    ) -> Iterator[Project]: ...

    def list_groups(
        self, *, min_access_level: int | None = None, all_available: bool | None = None
    ) -> Iterator[Group]: ...


def discover(name: str, client: ApiClient) -> SideProjects:
    user = client.current_user()
    if user.is_admin:
        writable_ids: set[int] | None = None  # everything is writable
    else:
        writable_ids = {
            p.id for p in client.list_projects(min_access_level=WRITE_LEVEL, simple=True)
        }
    projects = {
        p.id: ProjectView(
            id=p.id,
            path=p.path_with_namespace,
            namespace=p.namespace_full_path,
            default_branch=p.default_branch,
            archived=bool(p.archived),
            personal=p.namespace_kind == "user",
            writable=writable_ids is None or p.id in writable_ids,
        )
        for p in client.list_projects()
    }
    groups = frozenset(g.full_path.lower() for g in client.list_groups(all_available=True))
    maintainer = frozenset(
        g.full_path.lower() for g in client.list_groups(min_access_level=MAINTAINER_LEVEL)
    )
    return SideProjects(
        name=name,
        projects=projects,
        groups=groups,
        maintainer_groups=maintainer,
        is_admin=user.is_admin,
        can_create_group=user.can_create_group,
        username=user.username,
    )
