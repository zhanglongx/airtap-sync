"""A "side" is one end of the sync: here always a GitLab instance.

The executor only needs what ``Side`` offers (repository URL, credentials, LFS storage), so a
future media-based side (a bundle on a USB stick) can implement the same interface without the
executor noticing; tests use plain local repositories the same way.
"""

from dataclasses import dataclass
from typing import Protocol

from airtap_sync.core.config import NetworkConfig, SideConfig
from airtap_sync.gitsync.git import GitAuth
from airtap_sync.gitsync.gitlab import GitLabClient, GitLabError
from airtap_sync.gitsync.lfs import LfsClient, LfsEndpoint, LfsError


@dataclass(frozen=True, slots=True)
class RemoteProject:
    id: int
    path: str  # path_with_namespace as currently reported by the side


class Side(Protocol):
    key: str  # "a" or "b"
    name: str  # the name from the config, used in reports and conflict branch names
    auth: GitAuth

    def repo_url(self, path_with_namespace: str) -> str:
        """Git remote URL of a project."""
        ...

    def lfs_endpoint(self, project: RemoteProject) -> LfsEndpoint:
        """LFS storage of a project."""
        ...

    def ensure_lfs_enabled(self, project: RemoteProject) -> None:
        """Make sure the project accepts LFS objects (raises ``LfsError`` if it cannot)."""
        ...


class GitLabSide:
    """A GitLab instance reached with a personal access token over HTTP."""

    def __init__(self, config: SideConfig, network: NetworkConfig) -> None:
        self.config = config
        self.key = config.key
        self.name = config.name
        self.auth = GitAuth(
            token=config.token,
            proxy=config.proxy,
            low_speed_limit=network.git_low_speed_limit,
            low_speed_time=network.git_low_speed_time,
        )
        self.client = GitLabClient(
            config.api_url,
            config.token,
            proxy=config.proxy,
            timeout=network.api_timeout,
            retries=network.api_retries,
        )

    def repo_url(self, path_with_namespace: str) -> str:
        return self.config.repo_url(path_with_namespace)

    def lfs_endpoint(self, project: RemoteProject) -> LfsEndpoint:
        return LfsClient(self.repo_url(project.path), self.config.token, proxy=self.config.proxy)

    def ensure_lfs_enabled(self, project: RemoteProject) -> None:
        try:
            found = self.client.get_project(project.id)
            if found is None:
                raise LfsError(f"{self.name} 端找不到工程 {project.path}")
            if found.lfs_enabled is False:
                self.client.set_lfs_enabled(project.id, True)
        except GitLabError as exc:
            raise LfsError(
                f"{self.name} 端的工程 {project.path} 未启用 LFS，且无法开启：{exc}"
            ) from exc

    def close(self) -> None:
        self.client.close()


class ApiSide(Side, Protocol):
    """A side that also exposes the GitLab API (project discovery and creation)."""

    client: GitLabClient
