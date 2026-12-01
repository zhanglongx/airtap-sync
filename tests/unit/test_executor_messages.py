import pytest

from airtap_sync.gitsync.executor import describe_push_failure


@pytest.mark.parametrize(
    ("reason", "remote", "expected"),
    [
        (
            "pre-receive hook declined",
            "remote: GitLab: LFS objects are missing. Ensure...",
            "缺少 LFS 对象",
        ),
        (
            "pre-receive hook declined",
            "remote: GitLab: You are not allowed to push code to this project.",
            "没有该工程的推送权限",
        ),
        (
            "pre-receive hook declined",
            "remote: GitLab: You are not allowed to force push code to a protected branch",
            "受保护分支不允许强制推送",
        ),
        (
            "pre-receive hook declined",
            "remote: GitLab: The default branch of a project cannot be deleted.",
            "默认分支不能删除",
        ),
        (
            "pre-receive hook declined",
            "remote: A default branch (e.g. master) does not yet exist for g/p\n"
            "remote: Ask a project Owner or Maintainer",
            "不是该工程的 Maintainer",
        ),
        (
            "failed to update ref",
            "remote: error: cannot lock ref 'refs/heads/airtap/x'",
            "引用名冲突",
        ),
    ],
)
def test_known_failures_get_a_readable_explanation(reason: str, remote: str, expected: str) -> None:
    text = describe_push_failure(reason, remote)
    assert expected in text and reason in text


def test_unknown_failures_keep_git_reason_and_remote_lines() -> None:
    text = describe_push_failure(
        "pre-receive hook declined", "remote: something odd\nremote:\nTo http://x"
    )
    assert text == "pre-receive hook declined；something odd"


def test_without_remote_lines_only_the_reason_is_returned() -> None:
    assert describe_push_failure("stale info", "") == "stale info"
