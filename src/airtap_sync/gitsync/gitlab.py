"""GitLab v4 REST client (just what the sync needs).

Behaviour verified against GitLab 13.1.3 (see docs/m1-verification.md):
- permission checks must use the server-side ``min_access_level`` filter, not the
  ``permissions`` field of a project;
- ``simple=true`` project lists lack ``archived``, ``empty_repo`` and ``lfs_enabled``;
- ``GET /user`` has no ``is_admin`` field for non-admins.

Idempotent requests (GET/PUT/DELETE) are retried on network errors and 429/5xx;
POST is never retried, because a lost response may hide a successful creation.
"""

import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import httpx

log = logging.getLogger(__name__)

PER_PAGE = 100
_RETRY_STATUS = {429, 500, 502, 503, 504}
_IDEMPOTENT = {"GET", "PUT", "DELETE", "HEAD"}


class GitLabError(Exception):
    """An API call failed."""

    def __init__(self, status: int | None, method: str, path: str, detail: str) -> None:
        self.status = status
        self.method = method
        self.path = path
        self.detail = detail
        where = f"HTTP {status}" if status is not None else "网络错误"
        super().__init__(f"GitLab API 调用失败（{where}）：{method} {path}：{detail}")


class GitLabAuthError(GitLabError):
    """401: the token is wrong, expired or revoked."""


@dataclass(frozen=True, slots=True)
class User:
    id: int
    username: str
    is_admin: bool
    can_create_group: bool
    can_create_project: bool


@dataclass(frozen=True, slots=True)
class Group:
    id: int
    name: str
    path: str
    full_path: str
    description: str
    visibility: str
    parent_id: int | None


@dataclass(frozen=True, slots=True)
class Project:
    id: int
    name: str
    path: str
    path_with_namespace: str
    description: str
    default_branch: str | None
    namespace_id: int
    namespace_kind: str  # "group" or "user" (personal namespace)
    namespace_full_path: str
    # The fields below are missing from ``simple=true`` listings and are then ``None``.
    visibility: str | None = None
    archived: bool | None = None
    empty_repo: bool | None = None
    lfs_enabled: bool | None = None


def _group(d: dict[str, Any]) -> Group:
    return Group(
        id=d["id"],
        name=d["name"],
        path=d["path"],
        full_path=d["full_path"],
        description=d.get("description") or "",
        visibility=d.get("visibility") or "private",
        parent_id=d.get("parent_id"),
    )


def _project(d: dict[str, Any]) -> Project:
    ns = d.get("namespace") or {}
    return Project(
        id=d["id"],
        name=d["name"],
        path=d["path"],
        path_with_namespace=d["path_with_namespace"],
        description=d.get("description") or "",
        default_branch=d.get("default_branch"),
        namespace_id=ns.get("id", 0),
        namespace_kind=ns.get("kind", "group"),
        namespace_full_path=ns.get("full_path", ""),
        visibility=d.get("visibility"),
        archived=d.get("archived"),
        empty_repo=d.get("empty_repo"),
        lfs_enabled=d.get("lfs_enabled"),
    )


def _error_detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text.strip()[:300]
    if isinstance(body, dict):
        for key in ("message", "error"):
            if key in body:
                return str(body[key])
    return str(body)[:300]


class GitLabClient:
    def __init__(
        self,
        api_url: str,
        token: str,
        *,
        proxy: str | None = None,
        timeout: float = 30.0,
        retries: int = 3,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._retries = retries
        self._sleep = sleep
        self._http = httpx.Client(
            base_url=api_url.rstrip("/") + "/",
            headers={"PRIVATE-TOKEN": token},
            timeout=timeout,
            trust_env=False,  # the system proxy must not leak in; use the per-side proxy
            proxy=proxy,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "GitLabClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- plumbing -----------------------------------------------------------

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        attempts = (self._retries if method in _IDEMPOTENT else 0) + 1
        for attempt in range(attempts):
            last = attempt == attempts - 1
            try:
                response = self._http.request(method, path.lstrip("/"), **kwargs)
            except httpx.TransportError as exc:
                if last:
                    raise GitLabError(None, method, path, str(exc) or type(exc).__name__) from exc
                log.warning("%s %s 失败（%s），重试", method, path, type(exc).__name__)
                self._sleep(0.5 * 2**attempt)
                continue
            if response.status_code in _RETRY_STATUS and not last:
                log.warning("%s %s 返回 %s，重试", method, path, response.status_code)
                self._sleep(self._retry_delay(response, attempt))
                continue
            return response
        raise AssertionError("unreachable")

    @staticmethod
    def _retry_delay(response: httpx.Response, attempt: int) -> float:
        retry_after = response.headers.get("Retry-After", "")
        if retry_after.isdigit():
            return min(float(retry_after), 60.0)
        return 0.5 * 2**attempt

    def _check(self, response: httpx.Response, method: str, path: str) -> httpx.Response:
        if response.is_success:
            return response
        error_cls = GitLabAuthError if response.status_code == 401 else GitLabError
        raise error_cls(response.status_code, method, path, _error_detail(response))

    def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        return self._check(self._request(method, path, **kwargs), method, path).json()

    def _paged(self, path: str, **params: Any) -> Iterator[dict[str, Any]]:
        page: str | int = 1
        while page:
            response = self._check(
                self._request("GET", path, params={**params, "per_page": PER_PAGE, "page": page}),
                "GET",
                path,
            )
            yield from response.json()
            page = response.headers.get("x-next-page", "")

    @staticmethod
    def _flags(**params: Any) -> dict[str, Any]:
        """Drop unset parameters and render booleans the way GitLab expects."""
        return {
            k: ("true" if v is True else "false" if v is False else v)
            for k, v in params.items()
            if v is not None
        }

    # -- reading ------------------------------------------------------------

    def version(self) -> str:
        return str(self._json("GET", "version")["version"])

    def current_user(self) -> User:
        d = self._json("GET", "user")
        return User(
            id=d["id"],
            username=d["username"],
            is_admin=bool(d.get("is_admin")),
            can_create_group=bool(d.get("can_create_group")),
            can_create_project=bool(d.get("can_create_project")),
        )

    def list_projects(
        self,
        *,
        min_access_level: int | None = None,
        simple: bool = False,
        archived: bool | None = None,
    ) -> Iterator[Project]:
        params = self._flags(
            min_access_level=min_access_level, simple=simple or None, archived=archived
        )
        for d in self._paged("projects", **params):
            yield _project(d)

    def count_projects(self, *, min_access_level: int | None = None) -> int:
        """Number of projects visible with the given filter (from the ``x-total`` header)."""
        params = self._flags(min_access_level=min_access_level, simple=True, per_page=1)
        response = self._check(self._request("GET", "projects", params=params), "GET", "projects")
        total = response.headers.get("x-total", "")
        if total.isdigit():
            return int(total)
        return sum(1 for _ in self.list_projects(min_access_level=min_access_level, simple=True))

    def list_groups(
        self, *, min_access_level: int | None = None, all_available: bool | None = None
    ) -> Iterator[Group]:
        params = self._flags(min_access_level=min_access_level, all_available=all_available)
        for d in self._paged("groups", **params):
            yield _group(d)

    def find_user(self, username: str) -> int | None:
        """ID of a user by name (the API only answers this for administrators)."""
        found = self._json("GET", "users", params={"username": username})
        return found[0]["id"] if found else None

    def get_group(self, full_path: str) -> Group | None:
        path = f"groups/{full_path.replace('/', '%2F')}"
        response = self._request("GET", path)
        if response.status_code == 404:
            return None
        return _group(self._check(response, "GET", path).json())

    def get_project(self, project: int | str) -> Project | None:
        """Look a project up by numeric ID or ``path_with_namespace``; ``None`` if absent."""
        key = project if isinstance(project, int) else project.replace("/", "%2F")
        path = f"projects/{key}"
        response = self._request("GET", path)
        if response.status_code == 404:
            return None
        return _project(self._check(response, "GET", path).json())

    # -- writing ------------------------------------------------------------

    def create_group(
        self,
        name: str,
        path: str,
        *,
        parent_id: int | None = None,
        description: str = "",
        visibility: str = "private",
    ) -> Group:
        data = self._flags(
            name=name,
            path=path,
            parent_id=parent_id,
            description=description,
            visibility=visibility,
        )
        return _group(self._json("POST", "groups", data=data))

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
        """Create a project in a group; ``namespace_id=None`` means the account's own namespace."""
        data = self._flags(
            name=name,
            path=path,
            namespace_id=namespace_id,
            description=description,
            visibility=visibility,
            lfs_enabled=lfs_enabled,
        )
        return _project(self._json("POST", "projects", data=data))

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
        """Create a project in another user's personal namespace (administrators only)."""
        data = self._flags(
            name=name,
            path=path,
            description=description,
            visibility=visibility,
            lfs_enabled=lfs_enabled,
        )
        return _project(self._json("POST", f"projects/user/{user_id}", data=data))

    def set_lfs_enabled(self, project_id: int, enabled: bool) -> None:
        self._json("PUT", f"projects/{project_id}", data=self._flags(lfs_enabled=enabled))

    def set_default_branch(self, project_id: int, branch: str) -> None:
        self._json("PUT", f"projects/{project_id}", data={"default_branch": branch})
