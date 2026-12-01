"""``config check``: connectivity, token, permission summary and tool versions."""

import logging
from dataclasses import dataclass

from airtap_sync.core.config import Config, SideConfig
from airtap_sync.gitsync.discover import MAINTAINER_LEVEL, WRITE_LEVEL
from airtap_sync.gitsync.git import MIN_GIT_VERSION, GitAuth, git_version, ls_remote
from airtap_sync.gitsync.gitlab import GitLabClient, GitLabError

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CheckLine:
    ok: bool
    text: str


def check_git() -> CheckLine:
    try:
        version = git_version()
    except FileNotFoundError:
        return CheckLine(False, "找不到 git，请先安装 Git 并加入 PATH")
    text = ".".join(map(str, version))
    if version[:2] < MIN_GIT_VERSION:
        need = ".".join(map(str, MIN_GIT_VERSION))
        return CheckLine(
            False, f"git {text} 版本过低，需要 {need} 或更高（认证信息通过环境变量传给 git）"
        )
    return CheckLine(True, f"git {text}")


def check_side(side: SideConfig, config: Config) -> list[CheckLine]:
    """Probe one GitLab: version, token, account, project counts and a real git access."""
    label = f"端 {side.key}（{side.name}）{side.url}"
    lines: list[CheckLine] = []
    net = config.network
    try:
        with GitLabClient(
            side.api_url,
            side.token,
            proxy=side.proxy,
            timeout=net.api_timeout,
            retries=net.api_retries,
        ) as client:
            version = client.version()
            user = client.current_user()
            role = "管理员" if user.is_admin else "普通用户"
            lines.append(
                CheckLine(True, f"{label}：GitLab {version}，账号 {user.username}（{role}）")
            )
            if user.is_admin:
                # min_access_level would hide other users' personal projects from an admin.
                total = writable = client.count_projects()
                lines.append(CheckLine(True, f"  工程 {total} 个（管理员令牌，视为全部可写）"))
            else:
                total = client.count_projects()
                writable = client.count_projects(min_access_level=WRITE_LEVEL)
                lines.append(
                    CheckLine(
                        True, f"  可见工程 {total} 个，其中可推送（Developer 及以上）{writable} 个"
                    )
                )
                groups = sum(1 for _ in client.list_groups(min_access_level=MAINTAINER_LEVEL))
                create_group = "是" if user.can_create_group else "否"
                lines.append(
                    CheckLine(
                        True,
                        f"  可创建子群组的群组（Maintainer 及以上）{groups} 个，"
                        f"可创建顶层群组：{create_group}",
                    )
                )
            first = next(
                client.list_projects(
                    min_access_level=None if user.is_admin else WRITE_LEVEL, simple=True
                ),
                None,
            )
    except GitLabError as exc:
        return [*lines, CheckLine(False, f"{label}：{exc}")]
    if first is None:
        lines.append(CheckLine(True, "  没有可测试 git 访问的工程，已跳过"))
        return lines
    auth = GitAuth(side.token, side.proxy, net.git_low_speed_limit, net.git_low_speed_time)
    try:
        ls_remote(side.repo_url(first.path_with_namespace), auth, timeout=60)
    except Exception as exc:  # ProcError, ProcTimeoutError, FileNotFoundError
        lines.append(CheckLine(False, f"  git 访问 {first.path_with_namespace} 失败：{exc}"))
    else:
        lines.append(CheckLine(True, f"  git 访问 {first.path_with_namespace} 正常"))
    return lines


def run_checks(config: Config) -> list[CheckLine]:
    lines = [check_git()]
    for side in (config.side_a, config.side_b):
        lines.extend(check_side(side, config))
    return lines
