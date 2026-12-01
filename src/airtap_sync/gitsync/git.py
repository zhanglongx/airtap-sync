"""git command wrapper.

Authentication and proxy settings reach git only through environment variables
(``GIT_CONFIG_COUNT`` / ``GIT_CONFIG_KEY_n`` / ``GIT_CONFIG_VALUE_n``, Git >= 2.31),
so the token never shows up in a URL, a command line, a log or a report.

Findings that shape this module (docs/m1-verification.md):
- git over HTTP only accepts ``Authorization: Basic``; ``PRIVATE-TOKEN``/Bearer do not work;
- GitLab does not reject non-fast-forward updates of unprotected branches, so every
  update carries an explicit ``--force-with-lease`` and fast-forwardness is verified
  locally before pushing;
- an annotated tag is listed twice by ``ls-remote`` (the tag object and ``name^{}``).
"""

import base64
import logging
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from airtap_sync.core.proc import ProcError, ProcResult, run

log = logging.getLogger(__name__)

MIN_GIT_VERSION = (2, 31)

_VERSION_RE = re.compile(r"git version (\d+)\.(\d+)(?:\.(\d+))?")
_PORCELAIN_RE = re.compile(
    r"^(?P<flag>[ +\-*!=])\t(?P<src>[^\t]*):(?P<dst>[^\t]*)\t(?P<summary>.*)$"
)

HEADS_AND_TAGS = ("refs/heads/*", "refs/tags/*")


@dataclass(frozen=True, slots=True)
class GitAuth:
    """Everything needed to talk to one GitLab side over HTTP."""

    token: str
    proxy: str | None = None
    low_speed_limit: int = 1000
    low_speed_time: int = 60

    def env(self) -> dict[str, str]:
        credentials = base64.b64encode(f"oauth2:{self.token}".encode()).decode("ascii")
        config: list[tuple[str, str]] = [
            # An empty value resets the (multi-valued) setting, discarding whatever the user's
            # own git config contributes: credential helpers (Windows would pop up a dialog)
            # and extra headers.
            ("credential.helper", ""),
            ("http.extraHeader", ""),
            ("http.extraHeader", f"Authorization: Basic {credentials}"),
            ("http.lowSpeedLimit", str(self.low_speed_limit)),
            ("http.lowSpeedTime", str(self.low_speed_time)),
            ("core.quotepath", "off"),
        ]
        if self.proxy:
            config.append(("http.proxy", self.proxy))
        env = {
            "GIT_CONFIG_COUNT": str(len(config)),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
            "GCM_INTERACTIVE": "never",
            "GIT_LFS_SKIP_PUSH": "1",  # belt and braces: never let an LFS hook upload anything
        }
        for i, (key, value) in enumerate(config):
            env[f"GIT_CONFIG_KEY_{i}"] = key
            env[f"GIT_CONFIG_VALUE_{i}"] = value
        # git honours http.proxy over the environment, but NO_PROXY applies to both:
        # "*" disables proxies altogether (system proxy ignored), empty lets http.proxy work.
        no_proxy = "" if self.proxy else "*"
        env["NO_PROXY"] = env["no_proxy"] = no_proxy
        return env


def parse_git_version(text: str) -> tuple[int, int, int]:
    match = _VERSION_RE.search(text)
    if not match:
        raise ValueError(f"无法识别 git 版本：{text.strip()!r}")
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch or 0)


def git_version() -> tuple[int, int, int]:
    """Version of the installed git. Raises ``FileNotFoundError`` if git is missing."""
    return parse_git_version(run(["git", "--version"]).stdout)


def parse_ls_remote(output: str) -> dict[str, str]:
    """Parse ``git ls-remote`` output into ``{ref: sha}``, dropping peeled ``^{}`` lines."""
    refs: dict[str, str] = {}
    for line in output.splitlines():
        sha, _, ref = line.partition("\t")
        if not ref or ref.endswith("^{}"):
            continue
        refs[ref] = sha
    return refs


def ls_remote(
    url: str,
    auth: GitAuth,
    patterns: Sequence[str] = HEADS_AND_TAGS,
    *,
    timeout: float | None = 300,
) -> dict[str, str]:
    """Refs of a remote repository (heads and tags by default); empty for an empty repository."""
    result = run(["git", "ls-remote", url, *patterns], env=auth.env(), timeout=timeout)
    return parse_ls_remote(result.stdout)


@dataclass(frozen=True, slots=True)
class RefUpdate:
    """One ref change to push, compare-and-swap style."""

    ref: str  # full destination ref on the remote, e.g. refs/heads/main
    new: str | None  # local ref or sha to push; None deletes the remote ref
    expected: str | None  # value the remote ref must currently have; None = must not exist
    force: bool = False  # allow a non-fast-forward update (only for airtap/conflict/ refs)


@dataclass(frozen=True, slots=True)
class RefResult:
    ref: str
    ok: bool
    summary: str = ""  # e.g. "[new branch]", "[rejected] (stale info)"
    reason: str = ""  # why it was not pushed, when ``ok`` is false

    @property
    def stale(self) -> bool:
        """The remote ref no longer had the expected value (somebody else changed it)."""
        return not self.ok and "stale info" in self.reason


@dataclass(frozen=True, slots=True)
class PushResult:
    results: list[RefResult]
    remote_messages: str  # stderr of git; includes GitLab's "remote:" hook output


class Repo:
    """A (bare) cache repository."""

    def __init__(self, path: Path) -> None:
        self.path = path

    # -- plumbing -----------------------------------------------------------

    def _git(
        self,
        *args: str,
        auth: GitAuth | None = None,
        check: bool = True,
        timeout: float | None = None,
        input: bytes | None = None,
    ) -> ProcResult:
        env = auth.env() if auth else None
        return run(
            ["git", "-C", self.path, *args], env=env, check=check, timeout=timeout, input=input
        )

    @classmethod
    def init_bare(cls, path: Path) -> "Repo":
        path.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "init", "--bare", "--quiet", path])
        repo = cls(path)
        # Background gc would race with cache eviction (and lock files on Windows).
        repo._git("config", "gc.autoDetach", "false")
        return repo

    def exists(self) -> bool:
        return (self.path / "HEAD").is_file()

    def ensure_remote(self, key: str, url: str) -> None:
        """Point remote ``key`` ('a' or 'b') at ``url``, mirroring it under refs/airtap/<key>/."""
        have = self._git("remote", check=False).stdout.split()
        if key in have:
            self._git("remote", "set-url", key, url)
        else:
            self._git("remote", "add", key, url)
        self._git(
            "config",
            "--replace-all",
            f"remote.{key}.fetch",
            f"+refs/heads/*:refs/airtap/{key}/heads/*",
        )
        self._git(
            "config", "--add", f"remote.{key}.fetch", f"+refs/tags/*:refs/airtap/{key}/tags/*"
        )
        # Without this, tags of both sides would be fetched into (and clobber) refs/tags/.
        self._git("config", f"remote.{key}.tagopt", "--no-tags")

    # -- reading ------------------------------------------------------------

    def fetch(self, key: str, auth: GitAuth, *, timeout: float | None = None) -> None:
        """Fetch heads and tags of a side into ``refs/airtap/<key>/``, pruning deleted refs."""
        self._git("fetch", "--quiet", "--prune", "--no-tags", key, auth=auth, timeout=timeout)

    def refs(self, prefix: str) -> dict[str, str]:
        """``{ref: sha}`` of local refs under ``prefix`` (tags map to the tag object)."""
        out = self._git("for-each-ref", "--format=%(objectname) %(refname)", prefix).stdout
        refs = {}
        for line in out.splitlines():
            sha, _, ref = line.partition(" ")
            refs[ref] = sha
        return refs

    def has_object(self, sha: str) -> bool:
        return self._git("cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        """True if ``ancestor`` is reachable from ``descendant`` (equal commits count)."""
        result = self._git("merge-base", "--is-ancestor", ancestor, descendant, check=False)
        if result.returncode not in (0, 1):
            raise ProcError(result)
        return result.returncode == 0

    def blobs_introduced(
        self, new: Sequence[str], exclude_globs: Sequence[str] = (), max_size: int = 1024
    ) -> dict[str, bytes]:
        """Contents of the small blobs reachable from ``new`` but not from the excluded refs.

        This is how LFS pointer files are found: they are tiny text blobs. ``exclude_globs``
        are ref patterns such as ``refs/airtap/b/*`` (what the other side already has).
        """
        if not new:
            return {}
        args = ["rev-list", "--objects", *new]
        if exclude_globs:
            args += ["--not", *[f"--glob={g}" for g in exclude_globs]]
        listing = self._git(*args).stdout.splitlines()
        ids = "\n".join(line.split(" ", 1)[0] for line in listing if line) + "\n"
        checked = self._git(
            "cat-file",
            "--batch-check=%(objecttype) %(objectname) %(objectsize)",
            input=ids.encode("ascii"),
        ).stdout.splitlines()
        small = [
            parts[1]
            for parts in (line.split() for line in checked)
            if len(parts) == 3 and parts[0] == "blob" and int(parts[2]) <= max_size
        ]
        if not small:
            return {}
        raw = run(
            ["git", "-C", self.path, "cat-file", "--batch"],
            input=("\n".join(small) + "\n").encode("ascii"),
            binary=True,
        ).stdout_bytes
        return _parse_cat_file_batch(raw)

    def size_bytes(self) -> int:
        """Disk usage of the repository directory."""
        total = 0
        for root, _dirs, files in os.walk(self.path):
            for name in files:
                try:
                    total += os.path.getsize(os.path.join(root, name))
                except OSError:
                    pass  # vanished between listing and stat
        return total

    # -- writing ------------------------------------------------------------

    def push(
        self,
        key: str,
        auth: GitAuth,
        updates: Sequence[RefUpdate],
        *,
        timeout: float | None = None,
    ) -> PushResult:
        """Push ref updates; each one is independent and reported on its own.

        Every update is guarded by ``--force-with-lease=<ref>:<expected>``. Because a lease
        also lifts git's own fast-forward check, updates that are not ``force`` are first
        verified locally (``expected`` must be an ancestor of ``new``) and refused otherwise.
        """
        results: dict[str, RefResult] = {}
        args: list[str] = []
        for u in updates:
            problem = self._precheck(u)
            if problem:
                results[u.ref] = RefResult(u.ref, False, "[not pushed]", problem)
                continue
            args.append(f"--force-with-lease={u.ref}:{u.expected or ''}")
        refspecs = [
            f":{u.ref}" if u.new is None else f"{'+' if u.force else ''}{u.new}:{u.ref}"
            for u in updates
            if u.ref not in results
        ]
        stderr = ""
        if refspecs:
            result = self._git(
                "push", "--porcelain", "--no-verify", *args, key, *refspecs,
                auth=auth, check=False, timeout=timeout,
            )  # fmt: skip
            if result.returncode not in (0, 1):
                raise ProcError(result)  # connection/authentication failure, not a ref rejection
            stderr = result.stderr
            results.update({r.ref: r for r in _parse_porcelain(result.stdout)})
            for u in updates:
                if u.ref not in results:
                    results[u.ref] = RefResult(
                        u.ref, False, "[not pushed]", stderr.strip()[-500:] or "git 未报告结果"
                    )
        return PushResult([results[u.ref] for u in updates], stderr)

    def _precheck(self, u: RefUpdate) -> str:
        if u.new is None or u.force or u.expected is None:
            return ""
        if not self.has_object(u.expected):
            return "对端当前的提交在本地缓存中不存在，无法确认是快进"
        if not self.is_ancestor(u.expected, u.new):
            return "不是快进更新"
        return ""


def _parse_cat_file_batch(raw: bytes) -> dict[str, bytes]:
    """Parse ``git cat-file --batch`` output: ``<sha> <type> <size>\\n<content>\\n`` per object."""
    blobs: dict[str, bytes] = {}
    pos = 0
    while pos < len(raw):
        end = raw.index(b"\n", pos)
        header = raw[pos:end].split()
        pos = end + 1
        if len(header) == 3:  # "<sha> <type> <size>"; a missing object has two fields
            size = int(header[2])
            blobs[header[0].decode("ascii")] = raw[pos : pos + size]
            pos += size + 1
    return blobs


def _parse_porcelain(output: str) -> list[RefResult]:
    results = []
    for line in output.splitlines():
        match = _PORCELAIN_RE.match(line)
        if not match:
            continue
        ok = match["flag"] != "!"
        summary = match["summary"]
        reason = ""
        if not ok:
            reason = re.sub(r"^\[[^\]]*\]\s*", "", summary).strip("() ") or summary
        results.append(RefResult(match["dst"], ok, summary, reason))
    return results
