from pathlib import Path

from airtap_sync.gitsync.discover import discover
from tests.fakes import FakeGitLab


def build(tmp_path: Path, **kw) -> FakeGitLab:
    g = FakeGitLab(tmp_path, **kw)
    g.add_group("maint", role=40)
    g.add_group("maint/sub", role=40)  # inherited role
    g.add_group("dev", role=30)
    g.add_group("report", role=20)
    g.add_group("pub", role=0, visibility="public", public=True)
    g.add_project("maint/sub/deep")
    g.add_project("dev/p")
    g.add_project("report/p")
    g.add_project("pub/p", visibility="public")
    g.add_project("maint/archived", archived=True)
    g.add_project("alice/personal", personal=True, owner="alice", role=30)
    g.add_project("sync/own", personal=True, owner="sync")
    return g


def test_permissions_come_from_the_server_side_filter(tmp_path: Path) -> None:
    info = discover("office", build(tmp_path))
    writable = {v.path for v in info.projects.values() if v.writable}
    assert writable == {
        "maint/sub/deep",
        "dev/p",
        "maint/archived",
        "alice/personal",
        "sync/own",
    }
    assert {v.path for v in info.projects.values()} >= {
        "report/p",
        "pub/p",
    }  # visible, not writable
    deep = next(v for v in info.projects.values() if v.path == "maint/sub/deep")
    assert (deep.namespace, deep.personal, deep.archived) == ("maint/sub", False, False)
    assert next(v for v in info.projects.values() if v.path == "alice/personal").personal
    assert next(v for v in info.projects.values() if v.path == "maint/archived").archived


def test_groups_and_maintainer_groups(tmp_path: Path) -> None:
    info = discover("office", build(tmp_path))
    assert info.groups == {"maint", "maint/sub", "dev", "report", "pub"}  # the public one included
    assert info.maintainer_groups == {"maint", "maint/sub"}
    assert (info.is_admin, info.can_create_group, info.username) == (False, True, "sync")
    assert info.name == "office"


def test_admin_tokens_never_use_the_access_level_filter(tmp_path: Path) -> None:
    g = build(tmp_path, admin=True)
    info = discover("office", g)
    assert info.is_admin and all(v.writable for v in info.projects.values())
    assert any(v.path == "alice/personal" for v in info.projects.values())
    assert all(call[1] is None for call in g.calls if call[0] == "list_projects")
