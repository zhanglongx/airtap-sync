import os
import stat
from collections.abc import Callable
from pathlib import Path

import pytest

from airtap_sync.core.proc import ProcError
from airtap_sync.gitsync.git import GitAuth, RefUpdate, Repo, ls_remote
from tests.conftest import Work, git

AUTH = GitAuth("unused-for-file-urls")

MakeBare = Callable[[str], Path]
MakeWork = Callable[[str], Work]


def remote_refs(bare: Path) -> dict[str, str]:
    out = git("for-each-ref", "--format=%(objectname) %(refname)", cwd=bare)
    return {line.split(" ", 1)[1]: line.split(" ", 1)[0] for line in out.splitlines()}


@pytest.fixture
def cache(tmp_path: Path) -> Repo:
    return Repo.init_bare(tmp_path / "cache" / "1.git")


def test_ls_remote_returns_heads_and_tags_only(make_bare: MakeBare, make_work: MakeWork) -> None:
    bare, work = make_bare("a"), make_work()
    c1 = work.commit()
    tag_obj = work.tag("v1", annotated=True)
    work.tag("light")
    work.push(bare, "main", "--tags")
    work.push(bare, "main:refs/merge-requests/1/head", "main:refs/keep-around/x")
    refs = ls_remote(bare.as_uri(), AUTH)
    assert refs == {
        "refs/heads/main": c1,
        "refs/tags/v1": tag_obj,  # the tag object, not the peeled commit
        "refs/tags/light": c1,
    }


def test_ls_remote_of_an_empty_repository(make_bare: MakeBare) -> None:
    assert ls_remote(make_bare("empty").as_uri(), AUTH) == {}


def test_ls_remote_failure_raises(tmp_path: Path) -> None:
    with pytest.raises(ProcError):
        ls_remote((tmp_path / "missing.git").as_uri(), AUTH)


def test_init_bare_and_ensure_remote_is_idempotent(
    cache: Repo, make_bare: MakeBare, tmp_path: Path
) -> None:
    assert cache.exists()
    a1, a2 = make_bare("a1"), make_bare("a2")
    cache.ensure_remote("a", a1.as_uri())
    cache.ensure_remote("a", a1.as_uri())
    cache.ensure_remote("a", a2.as_uri())  # URL change is picked up
    assert git("config", "remote.a.url", cwd=cache.path) == a2.as_uri()
    assert git("config", "--get-all", "remote.a.fetch", cwd=cache.path).splitlines() == [
        "+refs/heads/*:refs/airtap/a/heads/*",
        "+refs/tags/*:refs/airtap/a/tags/*",
    ]
    assert git("config", "remote.a.tagopt", cwd=cache.path) == "--no-tags"
    assert git("config", "gc.autoDetach", cwd=cache.path) == "false"
    assert not Repo(tmp_path / "nothing.git").exists()


def test_fetch_mirrors_both_sides_without_mixing_tags(
    cache: Repo, make_bare: MakeBare, make_work: MakeWork
) -> None:
    bare_a, bare_b = make_bare("a"), make_bare("b")
    wa, wb = make_work("wa"), make_work("wb")
    ca = wa.commit("a1")
    cb = wb.commit("b1")
    tag_a = wa.tag("v1", annotated=True)
    wb.tag("v1")  # same tag name, different commit, on the other side
    wa.push(bare_a, "main", "--tags")
    wb.push(bare_b, "main", "--tags")
    cache.ensure_remote("a", bare_a.as_uri())
    cache.ensure_remote("b", bare_b.as_uri())
    cache.fetch("a", AUTH)
    cache.fetch("b", AUTH)
    assert cache.refs("refs/airtap/a/") == {
        "refs/airtap/a/heads/main": ca,
        "refs/airtap/a/tags/v1": tag_a,
    }
    assert cache.refs("refs/airtap/b/") == {
        "refs/airtap/b/heads/main": cb,
        "refs/airtap/b/tags/v1": cb,
    }
    assert cache.refs("refs/tags/") == {}  # nothing leaked into the shared namespace


def test_fetch_prunes_deleted_branches_and_follows_rewrites(
    cache: Repo, make_bare: MakeBare, make_work: MakeWork
) -> None:
    bare, work = make_bare("a"), make_work()
    c1 = work.commit()
    work.push(bare, "main", f"{c1}:refs/heads/gone")
    cache.ensure_remote("a", bare.as_uri())
    cache.fetch("a", AUTH)
    assert set(cache.refs("refs/airtap/a/")) == {
        "refs/airtap/a/heads/main",
        "refs/airtap/a/heads/gone",
    }
    rewritten = work.commit("rewritten", parent="HEAD~0")
    git(
        "push",
        "--quiet",
        "--force",
        bare,
        f"{rewritten}:refs/heads/main",
        ":refs/heads/gone",
        cwd=work.path,
    )
    cache.fetch("a", AUTH)
    assert cache.refs("refs/airtap/a/") == {"refs/airtap/a/heads/main": rewritten}


def test_fetch_failure_raises(cache: Repo, tmp_path: Path) -> None:
    cache.ensure_remote("a", (tmp_path / "missing.git").as_uri())
    with pytest.raises(ProcError):
        cache.fetch("a", AUTH)


def test_ancestry_and_object_presence(
    cache: Repo, make_bare: MakeBare, make_work: MakeWork
) -> None:
    bare, work = make_bare("a"), make_work()
    c1 = work.commit()
    c2 = work.commit()
    side = work.commit("side", parent=c1)
    work.push(bare, "main", f"{side}:refs/heads/side")
    cache.ensure_remote("a", bare.as_uri())
    cache.fetch("a", AUTH)
    assert cache.is_ancestor(c1, c2) and cache.is_ancestor(c2, c2)
    assert not cache.is_ancestor(c2, c1)
    assert not cache.is_ancestor(c2, side) and not cache.is_ancestor(side, c2)
    assert cache.has_object(c1) and not cache.has_object("1" * 40)
    with pytest.raises(ProcError):
        cache.is_ancestor("1" * 40, c1)  # an unknown object is an error, not "no"


def test_size_bytes_counts_files(cache: Repo, make_bare: MakeBare, make_work: MakeWork) -> None:
    before = cache.size_bytes()
    bare, work = make_bare("a"), make_work()
    work.commit()
    work.push(bare, "main")
    cache.ensure_remote("a", bare.as_uri())
    cache.fetch("a", AUTH)
    assert cache.size_bytes() > before > 0


class Pair:
    """A cache with a source side (`a`, already fetched) and a push target (`b`)."""

    def __init__(self, cache: Repo, make_bare: MakeBare, make_work: MakeWork) -> None:
        self.cache = cache
        self.src_bare, self.dst_bare = make_bare("a"), make_bare("b")
        self.work = make_work()
        cache.ensure_remote("a", self.src_bare.as_uri())
        cache.ensure_remote("b", self.dst_bare.as_uri())

    def seed(self, *refspecs: str) -> None:
        self.work.push(self.src_bare, *refspecs)
        self.cache.fetch("a", AUTH)

    def push(self, *updates: RefUpdate):
        return self.cache.push("b", AUTH, updates)

    def dst(self) -> dict[str, str]:
        return remote_refs(self.dst_bare)


@pytest.fixture
def pair(cache: Repo, make_bare: MakeBare, make_work: MakeWork) -> Pair:
    return Pair(cache, make_bare, make_work)


A_MAIN = "refs/airtap/a/heads/main"


def test_push_creates_a_branch_with_an_empty_lease(pair: Pair) -> None:
    c1 = pair.work.commit()
    pair.seed("main")
    result = pair.push(RefUpdate("refs/heads/main", A_MAIN, None))
    assert [(r.ref, r.ok) for r in result.results] == [("refs/heads/main", True)]
    assert "new branch" in result.results[0].summary
    assert pair.dst() == {"refs/heads/main": c1}


def test_create_fails_as_stale_when_the_ref_already_exists(pair: Pair) -> None:
    pair.work.commit()
    pair.seed("main")
    other = pair.work.commit("other")
    pair.work.push(pair.dst_bare, f"{other}:refs/heads/main")
    (r,) = pair.push(RefUpdate("refs/heads/main", A_MAIN, None)).results
    assert not r.ok and r.stale
    assert pair.dst() == {"refs/heads/main": other}


def test_fast_forward_update_with_the_right_lease(pair: Pair) -> None:
    c1 = pair.work.commit()
    pair.seed("main")
    pair.push(RefUpdate("refs/heads/main", A_MAIN, None))
    c2 = pair.work.commit()
    pair.seed("main")
    (r,) = pair.push(RefUpdate("refs/heads/main", A_MAIN, c1)).results
    assert r.ok and not r.stale
    assert pair.dst() == {"refs/heads/main": c2}


def test_stale_lease_is_refused_and_flagged(pair: Pair) -> None:
    c1 = pair.work.commit()
    pair.seed("main")
    pair.push(RefUpdate("refs/heads/main", A_MAIN, None))
    c2 = pair.work.commit()
    pair.seed("main")
    # someone else moved the remote branch after we looked at it
    moved = pair.work.commit("moved", parent=c1)
    pair.work.push(pair.dst_bare, f"+{moved}:refs/heads/main")
    (r,) = pair.push(RefUpdate("refs/heads/main", A_MAIN, c1)).results
    assert not r.ok and r.stale
    assert pair.dst() == {"refs/heads/main": moved}
    assert c2 != moved


def test_non_fast_forward_is_refused_locally_even_though_the_lease_would_allow_it(
    pair: Pair,
) -> None:
    c1 = pair.work.commit()
    pair.seed("main")
    pair.push(RefUpdate("refs/heads/main", A_MAIN, None))
    # the target moved on to a commit that is not an ancestor of what we want to push
    diverged = pair.work.commit("diverged", parent=c1)
    pair.work.push(pair.dst_bare, f"+{diverged}:refs/heads/main")
    pair.cache.fetch("b", AUTH)
    c2 = pair.work.commit("on main", parent=c1)
    pair.seed(f"+{c2}:refs/heads/main")
    (r,) = pair.push(RefUpdate("refs/heads/main", A_MAIN, diverged)).results
    assert not r.ok and "快进" in r.reason
    assert pair.dst() == {"refs/heads/main": diverged}


def test_unknown_expected_commit_is_refused_locally(pair: Pair) -> None:
    pair.work.commit()
    pair.seed("main")
    pair.push(RefUpdate("refs/heads/main", A_MAIN, None))
    (r,) = pair.push(RefUpdate("refs/heads/main", A_MAIN, "9" * 40)).results
    assert not r.ok and "本地缓存中不存在" in r.reason


def test_forced_update_of_a_conflict_branch(pair: Pair) -> None:
    c1 = pair.work.commit()
    pair.seed("main")
    conflict = "refs/heads/airtap/conflict/lab/main"
    pair.push(RefUpdate(conflict, A_MAIN, None))
    rewritten = pair.work.commit("rewritten", parent="HEAD~0")
    pair.seed(f"+{rewritten}:refs/heads/main")
    (r,) = pair.push(RefUpdate(conflict, A_MAIN, c1, force=True)).results
    assert r.ok
    assert pair.dst() == {conflict: rewritten}


def test_delete_with_lease(pair: Pair) -> None:
    c1 = pair.work.commit()
    pair.seed("main", f"{c1}:refs/heads/topic")
    pair.push(
        RefUpdate("refs/heads/main", A_MAIN, None),
        RefUpdate("refs/heads/topic", "refs/airtap/a/heads/topic", None),
    )
    wrong, right = "9" * 40, c1
    (r,) = pair.push(RefUpdate("refs/heads/topic", None, wrong)).results
    assert not r.ok and r.stale
    assert "refs/heads/topic" in pair.dst()
    (r,) = pair.push(RefUpdate("refs/heads/topic", None, right)).results
    assert r.ok and "deleted" in r.summary
    assert set(pair.dst()) == {"refs/heads/main"}


def test_tags_are_created_and_deleted_as_the_same_object(pair: Pair) -> None:
    pair.work.commit()
    tag_obj = pair.work.tag("v1", annotated=True)
    pair.seed("main", "--tags")
    (r,) = pair.push(RefUpdate("refs/tags/v1", "refs/airtap/a/tags/v1", None)).results
    assert r.ok and pair.dst() == {"refs/tags/v1": tag_obj}
    (r,) = pair.push(RefUpdate("refs/tags/v1", None, tag_obj)).results
    assert r.ok and pair.dst() == {}


def test_mixed_results_are_reported_per_ref_in_order(pair: Pair) -> None:
    c1 = pair.work.commit()
    pair.seed("main", f"{c1}:refs/heads/ok", f"{c1}:refs/heads/taken")
    other = pair.work.commit("other")
    pair.work.push(pair.dst_bare, f"{other}:refs/heads/taken")  # exists -> create is stale
    result = pair.push(
        RefUpdate("refs/heads/ok", "refs/airtap/a/heads/ok", None),
        RefUpdate("refs/heads/taken", "refs/airtap/a/heads/taken", None),
        RefUpdate("refs/heads/ok2", "refs/airtap/a/heads/ok", None),
    )
    assert [(r.ref, r.ok) for r in result.results] == [
        ("refs/heads/ok", True),
        ("refs/heads/taken", False),
        ("refs/heads/ok2", True),
    ]
    assert set(pair.dst()) == {"refs/heads/ok", "refs/heads/taken", "refs/heads/ok2"}


def test_non_ascii_branch_names(pair: Pair) -> None:
    c1 = pair.work.commit()
    pair.seed(f"{c1}:refs/heads/特性/测试")
    (r,) = pair.push(
        RefUpdate("refs/heads/特性/测试", "refs/airtap/a/heads/特性/测试", None)
    ).results
    assert r.ok and r.ref == "refs/heads/特性/测试"
    assert ls_remote(pair.dst_bare.as_uri(), AUTH) == {"refs/heads/特性/测试": c1}


@pytest.mark.skipif(os.name == "nt", reason="uses a /bin/sh hook")
def test_hook_rejection_is_reported_with_the_remote_message(pair: Pair) -> None:
    pair.work.commit()
    pair.seed("main")
    hook = pair.dst_bare / "hooks" / "pre-receive"
    hook.write_text('#!/bin/sh\necho "GitLab: LFS objects are missing" >&2\nexit 1\n')
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
    result = pair.push(RefUpdate("refs/heads/main", A_MAIN, None))
    (r,) = result.results
    assert not r.ok and not r.stale and "pre-receive hook declined" in r.reason
    assert "LFS objects are missing" in result.remote_messages
    assert pair.dst() == {}


def test_pushing_the_value_the_target_already_has_is_a_no_op_success(pair: Pair) -> None:
    c1 = pair.work.commit()
    pair.seed("main")
    pair.work.push(pair.dst_bare, "main")
    (r,) = pair.push(RefUpdate("refs/heads/main", A_MAIN, None)).results
    assert r.ok and "up to date" in r.summary
    assert pair.dst() == {"refs/heads/main": c1}


def test_missing_source_ref_is_reported_not_raised(pair: Pair) -> None:
    (r,) = pair.push(RefUpdate("refs/heads/x", "refs/airtap/a/heads/does-not-exist", None)).results
    assert not r.ok and r.reason


def test_connection_failure_raises(cache: Repo, tmp_path: Path, make_work: MakeWork) -> None:
    work = make_work()
    work.commit()
    cache.ensure_remote("a", (tmp_path / "src.git").as_uri())
    cache.ensure_remote("b", (tmp_path / "missing.git").as_uri())
    git("fetch", "--quiet", work.path, "main:refs/airtap/a/heads/main", cwd=cache.path)
    with pytest.raises(ProcError):
        cache.push("b", AUTH, [RefUpdate("refs/heads/main", A_MAIN, None)])


def test_updates_refused_locally_never_reach_git(pair: Pair) -> None:
    result = pair.push(RefUpdate("refs/heads/x", A_MAIN, "9" * 40))
    assert [r.ok for r in result.results] == [False]
    assert result.remote_messages == ""


def pointer(data: bytes) -> str:
    import hashlib

    oid = hashlib.sha256(data).hexdigest()
    return f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(data)}\n"


def test_blobs_introduced_finds_small_blobs_in_new_commits_only(
    cache: Repo, make_bare: MakeBare, make_work: MakeWork
) -> None:
    bare, work = make_bare("a"), make_work()
    old = work.commit_file("old.bin", pointer(b"old"))
    work.push(bare, "main")
    work.commit_file("big.txt", "x" * 5000)  # too large to be a pointer
    work.commit_file("new.bin", pointer(b"new"))
    new = work.commit_file("binary.dat", b"\x00\xff\xfe\x01 binary")  # not valid UTF-8
    work.push(bare, "main")
    cache.ensure_remote("a", bare.as_uri())
    cache.fetch("a", AUTH)
    git("update-ref", "refs/airtap/b/heads/main", old, cwd=cache.path)  # what the other side has

    found = cache.blobs_introduced([new], ["refs/airtap/b/*"])
    contents = sorted(found.values())
    assert pointer(b"new").encode() in contents and b"\x00\xff\xfe\x01 binary" in contents
    assert pointer(b"old").encode() not in contents  # already on the other side
    assert all(len(c) <= 1024 for c in contents)
    # without exclusions the whole history counts
    assert pointer(b"old").encode() in cache.blobs_introduced([new]).values()
    assert cache.blobs_introduced([]) == {}
    assert cache.blobs_introduced([old], ["refs/airtap/b/*"]) == {}  # nothing new


def test_blobs_introduced_through_an_annotated_tag(
    cache: Repo, make_bare: MakeBare, make_work: MakeWork
) -> None:
    bare, work = make_bare("a"), make_work()
    work.commit_file("x.bin", pointer(b"tagged"))
    tag = work.tag("v1", annotated=True)
    work.push(bare, "main", "v1")
    cache.ensure_remote("a", bare.as_uri())
    cache.fetch("a", AUTH)
    assert pointer(b"tagged").encode() in cache.blobs_introduced([tag]).values()
