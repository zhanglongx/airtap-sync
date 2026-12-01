"""Shared fixtures: a hermetic git environment and helpers to build local repositories."""

import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def hermetic_git(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Keep the developer's git configuration (hooks, helpers, rewrites) out of the tests."""
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(key, raising=False)
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "Test User")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "test@example.test")


def git(*args: str | Path, cwd: Path | None = None) -> str:
    """Run git for test setup and return stdout (raises on failure)."""
    result = subprocess.run(
        ["git", *map(str, args)],
        cwd=cwd,
        capture_output=True,
        check=True,
        text=True,
        encoding="utf-8",
    )
    return result.stdout.strip()


class Work:
    """A working clone used to create commits and to seed a bare 'remote' repository."""

    def __init__(self, path: Path) -> None:
        self.path = path
        git("init", "--quiet", "-b", "main", path)
        self.counter = 0

    def commit(self, message: str = "c", *, parent: str | None = None) -> str:
        """Create a commit (on top of HEAD, or of ``parent``) and return its sha."""
        self.counter += 1
        if parent is not None:
            git("checkout", "--quiet", "--detach", parent, cwd=self.path)
        (self.path / f"f{self.counter}.txt").write_text(f"{message} {self.counter}\n")
        git("add", "-A", cwd=self.path)
        git("commit", "--quiet", "-m", message, cwd=self.path)
        return git("rev-parse", "HEAD", cwd=self.path)

    def commit_file(self, name: str, content: str | bytes, message: str = "file") -> str:
        """Commit one file (created or overwritten) on top of HEAD and return the commit sha."""
        path = self.path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, str):
            content = content.encode("utf-8")  # write_text would turn \n into \r\n on Windows
        path.write_bytes(content)
        git("add", "-A", cwd=self.path)
        git("commit", "--quiet", "-m", message, cwd=self.path)
        return git("rev-parse", "HEAD", cwd=self.path)

    def tag(self, name: str, *, annotated: bool = False) -> str:
        if annotated:
            git("tag", "-a", "-m", f"tag {name}", name, cwd=self.path)
        else:
            git("tag", name, cwd=self.path)
        return git("rev-parse", f"refs/tags/{name}", cwd=self.path)

    def push(self, remote: Path, *refspecs: str) -> None:
        git("push", "--quiet", remote, *refspecs, cwd=self.path)


@pytest.fixture
def make_bare(tmp_path: Path) -> Callable[[str], Path]:
    def make(name: str) -> Path:
        path = tmp_path / f"{name}.git"
        git("init", "--bare", "--quiet", "-b", "main", path)
        return path

    return make


@pytest.fixture
def make_work(tmp_path: Path) -> Callable[[str], Work]:
    def make(name: str = "work") -> Work:
        return Work(tmp_path / name)

    return make
