from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from airtap_sync.core.config import Config, parse_config
from airtap_sync.core.proc import ProcError, ProcResult
from airtap_sync.gitsync import check
from airtap_sync.gitsync.gitlab import GitLabAuthError, Project, User


def make_config(tmp_path: Path) -> Config:
    raw = {
        "sides": {
            "a": {"name": "office", "url": "http://a.example", "token": "ta"},
            "b": {"name": "lab", "url": "http://b.example", "token": "tb"},
        }
    }
    return parse_config(raw, tmp_path / "config.toml")


def project(path: str = "g/p") -> Project:
    return Project(1, "p", "p", path, "", "main", 1, "group", "g")


class FakeClient:
    user = User(2, "sync", False, True, True)
    projects: list[Project] = [project()]
    fail: Exception | None = None
    calls: list[tuple[str, Any]] = []

    def __init__(self, api_url: str, token: str, **kwargs: Any) -> None:
        self.api_url = api_url

    def __enter__(self) -> "FakeClient":
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def version(self) -> str:
        if self.fail:
            raise self.fail
        return "13.1.3-ee"

    def current_user(self) -> User:
        return self.user

    def count_projects(self, *, min_access_level: int | None = None) -> int:
        self.calls.append(("count", min_access_level))
        return 10 if min_access_level is None else 4

    def list_groups(self, *, min_access_level: int | None = None) -> Iterator[Any]:
        self.calls.append(("groups", min_access_level))
        return iter([object(), object()])

    def list_projects(self, **kwargs: Any) -> Iterator[Project]:
        self.calls.append(("list", kwargs.get("min_access_level")))
        return iter(self.projects)


@pytest.fixture(autouse=True)
def fakes(monkeypatch: pytest.MonkeyPatch):
    FakeClient.user = User(2, "sync", False, True, True)
    FakeClient.projects = [project()]
    FakeClient.fail = None
    FakeClient.calls = []
    monkeypatch.setattr(check, "GitLabClient", FakeClient)
    monkeypatch.setattr(check, "ls_remote", lambda url, auth, **kw: {})
    monkeypatch.setattr(check, "git_version", lambda: (2, 43, 0))


def test_normal_user_summary(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    lines = check.check_side(config.side_a, config)
    assert all(line.ok for line in lines)
    text = "\n".join(line.text for line in lines)
    assert "账号 sync（普通用户）" in text and "可见工程 10 个" in text and "可推送" in text
    assert "4 个" in text and "可创建顶层群组：是" in text and "git 访问 g/p 正常" in text
    assert ("count", 30) in FakeClient.calls and ("groups", 40) in FakeClient.calls


def test_admin_does_not_use_min_access_level(tmp_path: Path) -> None:
    FakeClient.user = User(1, "root", True, True, True)
    config = make_config(tmp_path)
    lines = check.check_side(config.side_a, config)
    assert all(line.ok for line in lines)
    assert "管理员" in lines[0].text
    assert all(level is None for _kind, level in FakeClient.calls)


def test_auth_failure_is_reported_for_that_side(tmp_path: Path) -> None:
    FakeClient.fail = GitLabAuthError(401, "GET", "version", "401 Unauthorized")
    config = make_config(tmp_path)
    (line,) = check.check_side(config.side_b, config)
    assert not line.ok and "端 b（lab）" in line.text and "401" in line.text


def test_git_access_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def boom(url: str, auth: Any, **kw: Any) -> dict[str, str]:
        raise ProcError(ProcResult(("git",), 128, "", "fatal: Authentication failed"))

    monkeypatch.setattr(check, "ls_remote", boom)
    config = make_config(tmp_path)
    lines = check.check_side(config.side_a, config)
    assert not lines[-1].ok and "Authentication failed" in lines[-1].text


def test_no_project_to_try_git_on(tmp_path: Path) -> None:
    FakeClient.projects = []
    config = make_config(tmp_path)
    lines = check.check_side(config.side_a, config)
    assert all(line.ok for line in lines) and "已跳过" in lines[-1].text


def test_git_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    assert check.check_git().ok
    monkeypatch.setattr(check, "git_version", lambda: (2, 30, 9))
    old = check.check_git()
    assert not old.ok and "2.31" in old.text
    monkeypatch.setattr(check, "git_version", lambda: (2, 31, 0))
    assert check.check_git().ok

    def missing() -> tuple[int, int, int]:
        raise FileNotFoundError

    monkeypatch.setattr(check, "git_version", missing)
    gone = check.check_git()
    assert not gone.ok and "找不到 git" in gone.text


def test_run_checks_covers_git_and_both_sides(tmp_path: Path) -> None:
    lines = check.run_checks(make_config(tmp_path))
    assert lines[0].text.startswith("git ")
    assert sum("端 a" in line.text for line in lines) == 1
    assert sum("端 b" in line.text for line in lines) == 1
