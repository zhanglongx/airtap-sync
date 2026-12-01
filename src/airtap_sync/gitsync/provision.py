"""Creating the counterpart of a project that exists on one side only (dev-plan 2.5).

Missing groups are created outermost first, copying only name, path, description and
visibility; the project copies name, path, description and visibility and gets LFS enabled.
Members, protected branches, CI variables and the like are never copied.
"""

import logging
from dataclasses import dataclass

from airtap_sync.gitsync.gitlab import GitLabError, Group, Project
from airtap_sync.gitsync.project_planner import CreateSpec
from airtap_sync.gitsync.side import ApiSide

log = logging.getLogger(__name__)


class ProvisionError(Exception):
    """The counterpart could not be created; the message is meant for the report."""


@dataclass(frozen=True, slots=True)
class Provisioned:
    project: Project  # the new project on the target side
    created_groups: tuple[str, ...]  # full paths of the groups created on the way
    notes: tuple[str, ...] = ()  # things worth mentioning, e.g. a visibility downgrade


_TAKEN = "has already been taken"


def _explain(exc: GitLabError, what: str, path: str, target: str) -> ProvisionError:
    if _TAKEN in exc.detail:
        return ProvisionError(
            f"{target} 端已有同路径的{what} {path}，但同步账号看不到它"
            f"（可能是无权限的私有{what}），无法创建，请人工处理"
        )
    return ProvisionError(f"在 {target} 端创建{what} {path} 失败：{exc.detail}")


def _is_visibility_error(exc: GitLabError) -> bool:
    return exc.status == 400 and "isibility" in exc.detail


def provision(spec: CreateSpec, source: ApiSide, target: ApiSide) -> Provisioned:
    """Create the groups and the project described by ``spec`` on the target side."""
    src = source.client.get_project(spec.source.id)
    if src is None:
        raise ProvisionError(f"{source.name} 端的工程 {spec.source.path} 已不存在")
    created: list[str] = []
    notes: list[str] = []

    parent_path = "" if spec.source.personal else _parent_of_missing(spec)
    parent: Group | None = None
    if parent_path:
        parent = _existing_group(target, parent_path)
    for full_path in spec.missing_groups:
        parent = _create_group(spec, full_path, parent, source, target, notes)
        created.append(full_path)

    namespace = parent
    if namespace is None and not spec.source.personal:
        namespace = _existing_group(target, spec.namespace)
    project = _create_project(spec, src, namespace, target, notes)
    return Provisioned(project, tuple(created), tuple(notes))


def _parent_of_missing(spec: CreateSpec) -> str:
    """The deepest group of the namespace that already exists on the target ('' if none)."""
    segments = spec.namespace.split("/")
    existing = len(segments) - len(spec.missing_groups)
    return "/".join(segments[:existing])


def _existing_group(target: ApiSide, full_path: str) -> Group:
    group = target.client.get_group(full_path)
    if group is None:
        raise ProvisionError(f"{target.name} 端的群组 {full_path} 不可见，无法在其中创建")
    return group


def _create_group(
    spec: CreateSpec,
    full_path: str,
    parent: Group | None,
    source: ApiSide,
    target: ApiSide,
    notes: list[str],
) -> Group:
    segment = full_path.rpartition("/")[2]
    original = source.client.get_group(full_path)
    name = original.name if original else segment
    description = original.description if original else ""
    visibility = original.visibility if original else "private"
    parent_id = parent.id if parent else None
    try:
        try:
            return target.client.create_group(
                name, segment, parent_id=parent_id, description=description, visibility=visibility
            )
        except GitLabError as exc:
            if not (_is_visibility_error(exc) and parent is not None):
                raise
            notes.append(
                f"群组 {full_path} 的可见性 {visibility} 不被允许，改用 {parent.visibility}"
            )
            return target.client.create_group(
                name,
                segment,
                parent_id=parent_id,
                description=description,
                visibility=parent.visibility,
            )
    except GitLabError as exc:
        raise _explain(exc, "群组", full_path, target.name) from exc


def _create_project(
    spec: CreateSpec,
    src: Project,
    namespace: Group | None,
    target: ApiSide,
    notes: list[str],
) -> Project:
    visibility = src.visibility or "private"
    description = src.description

    def create(vis: str) -> Project:
        if spec.source.personal:
            return _create_personal(spec, src, target, description, vis)
        assert namespace is not None
        return target.client.create_project(
            src.name,
            src.path,
            namespace.id,
            description=description,
            visibility=vis,
            lfs_enabled=True,
        )

    try:
        try:
            return create(visibility)
        except GitLabError as exc:
            if not (_is_visibility_error(exc) and namespace is not None):
                raise
            notes.append(f"工程的可见性 {visibility} 不被允许，改用 {namespace.visibility}")
            return create(namespace.visibility)
    except GitLabError as exc:
        raise _explain(exc, "工程", spec.source.path, target.name) from exc


def _create_personal(
    spec: CreateSpec, src: Project, target: ApiSide, description: str, visibility: str
) -> Project:
    """A project in a personal namespace: our own, or (administrators) somebody else's."""
    user = target.client.current_user()
    if spec.namespace.lower() == user.username.lower():
        return target.client.create_project(
            src.name, src.path, None, description=description, visibility=visibility
        )
    owner = target.client.find_user(spec.namespace)
    if owner is None:
        raise GitLabError(404, "GET", "users", f"{target.name} 端没有用户 {spec.namespace}")
    return target.client.create_project_for_user(
        owner, src.name, src.path, description=description, visibility=visibility
    )


def describe(provisioned: Provisioned) -> str:
    """A one-line account of what was created, for the report."""
    parts = [f"群组 {g}" for g in provisioned.created_groups]
    parts.append(f"工程 {provisioned.project.path_with_namespace}")
    parts.extend(provisioned.notes)
    return "；".join(parts)
