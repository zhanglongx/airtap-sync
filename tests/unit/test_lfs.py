import base64
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from airtap_sync.gitsync.lfs import (
    BATCH_SIZE,
    LfsClient,
    LfsError,
    parse_pointer,
    pointers_in,
    transfer,
)
from tests.fakes import FakeLfs

REPO = "http://gl.example/g/p.git"
TOKEN = "s3cret"
BASIC = "Basic " + base64.b64encode(f"oauth2:{TOKEN}".encode()).decode()


def oid_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pointer_text(data: bytes) -> bytes:
    head = "version https://git-lfs.github.com/spec/v1"
    return f"{head}\noid sha256:{oid_of(data)}\nsize {len(data)}\n".encode()


# -- pointers -------------------------------------------------------------------------


def test_parse_pointer() -> None:
    p = parse_pointer(pointer_text(b"hello"))
    assert p is not None and p.oid == oid_of(b"hello") and p.size == 5


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"hello world\n",
        b"version https://git-lfs.github.com/spec/v2\noid sha256:" + b"a" * 64 + b"\nsize 1\n",
        b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"A" * 64 + b"\nsize 1\n",
        b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"a" * 63 + b"\nsize 1\n",
        b"version https://git-lfs.github.com/spec/v1\noid sha1:" + b"a" * 40 + b"\nsize 1\n",
        bytes(range(256)),
    ],
)
def test_non_pointers_are_rejected(data: bytes) -> None:
    assert parse_pointer(data) is None


def test_pointer_with_crlf_and_extra_lines_is_accepted() -> None:
    text = pointer_text(b"x").replace(b"\n", b"\r\n") + b"ext-0-foo sha256:abc\r\n"
    p = parse_pointer(text)
    assert p is not None and p.oid == oid_of(b"x")


def test_pointers_in_ignores_everything_else() -> None:
    blobs = {
        "1": pointer_text(b"a"),
        "2": b"plain",
        "3": pointer_text(b"bb"),
        "4": pointer_text(b"a"),
    }
    assert pointers_in(blobs) == {oid_of(b"a"): 1, oid_of(b"bb"): 2}


# -- batch client over a mock transport --------------------------------------------------


class Server:
    """A tiny LFS server: objects by oid; records requests."""

    def __init__(self, objects: dict[str, bytes] | None = None) -> None:
        self.objects = dict(objects or {})
        self.requests: list[httpx.Request] = []
        self.put_bodies: dict[str, bytes] = {}
        self.fail_put = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/info/lfs/objects/batch"):
            body = json.loads(request.content)
            return httpx.Response(
                200, json={"objects": [self._answer(body["operation"], o) for o in body["objects"]]}
            )
        parts = request.url.path.split("/")
        if request.method == "PUT":
            oid = parts[-2]  # .../objects/<oid>/<size>
            if self.fail_put:
                return httpx.Response(500)
            self.put_bodies[oid] = request.content
            self.objects[oid] = request.content
            return httpx.Response(200)
        if request.method == "GET":
            return httpx.Response(200, content=self.objects[parts[-1]])
        raise AssertionError(request)

    def _answer(self, operation: str, obj: dict) -> dict:
        oid, size = obj["oid"], obj["size"]
        href = f"http://gl.example/g/p.git/gitlab-lfs/objects/{oid}"
        header = {"Authorization": BASIC}
        if operation == "download":
            if oid not in self.objects:
                return {
                    "oid": oid,
                    "size": size,
                    "error": {"code": 404, "message": "Object does not exist"},
                }
            return {
                "oid": oid,
                "size": size,
                "actions": {"download": {"href": href, "header": header}},
            }
        if oid in self.objects:
            return {"oid": oid, "size": size}  # already stored: no actions
        return {
            "oid": oid,
            "size": size,
            "actions": {
                "upload": {
                    "href": f"{href}/{size}",
                    "header": {**header, "Content-Type": "application/octet-stream"},
                }
            },
        }


def client(server: Server) -> LfsClient:
    return LfsClient(REPO, TOKEN, transport=httpx.MockTransport(server))


def test_missing_asks_for_an_upload_and_returns_objects_without_stored_copy(tmp_path: Path) -> None:
    server = Server({oid_of(b"have"): b"have"})
    c = client(server)
    objects = {oid_of(b"have"): 4, oid_of(b"new"): 3}
    assert c.missing(objects) == {oid_of(b"new")}
    request = server.requests[0]
    assert request.url == "http://gl.example/g/p.git/info/lfs/objects/batch"
    assert request.headers["Authorization"] == BASIC
    body = json.loads(request.content)
    assert body["operation"] == "upload" and body["transfers"] == ["basic"]


def test_missing_splits_large_requests() -> None:
    server = Server()
    objects = {oid_of(str(i).encode()): 1 for i in range(2 * BATCH_SIZE + 5)}
    assert client(server).missing(objects) == set(objects)
    assert len(server.requests) == 3


def test_upload_uses_the_action_headers_and_never_a_second_authorization(tmp_path: Path) -> None:
    server = Server()
    c = client(server)
    data = b"payload" * 1000
    oid = oid_of(data)
    path = tmp_path / "obj"
    path.write_bytes(data)
    assert c.missing({oid: len(data)}) == {oid}
    c.upload(oid, len(data), path)
    put = [r for r in server.requests if r.method == "PUT"][0]
    assert [k for k, _ in put.headers.multi_items() if k.lower() == "authorization"] == [
        "authorization"
    ]
    assert put.headers["Content-Type"] == "application/octet-stream"
    assert put.headers["Content-Length"] == str(len(data))
    assert server.put_bodies[oid] == data


def test_upload_without_a_prior_query_asks_first_and_skips_stored_objects(tmp_path: Path) -> None:
    data = b"abc"
    oid = oid_of(data)
    path = tmp_path / "obj"
    path.write_bytes(data)
    server = Server({oid: data})
    client(server).upload(oid, 3, path)
    assert not [r for r in server.requests if r.method == "PUT"]
    server = Server()
    client(server).upload(oid, 3, path)
    assert server.put_bodies == {oid: data}


def test_failed_put_is_an_error(tmp_path: Path) -> None:
    server = Server()
    server.fail_put = True
    path = tmp_path / "obj"
    path.write_bytes(b"abc")
    with pytest.raises(LfsError, match="HTTP 500"):
        client(server).upload(oid_of(b"abc"), 3, path)


def test_download_streams_to_a_file_and_verifies_the_checksum(tmp_path: Path) -> None:
    data = b"x" * 3_000_000
    server = Server({oid_of(data): data})
    dest = tmp_path / "out"
    client(server).download(oid_of(data), len(data), dest)
    assert dest.read_bytes() == data


def test_download_detects_corruption_and_wrong_sizes(tmp_path: Path) -> None:
    data = b"genuine"
    server = Server({oid_of(data): b"tampered"})
    with pytest.raises(LfsError, match="校验不一致"):
        client(server).download(oid_of(data), len(data), tmp_path / "out")
    server = Server({oid_of(data): data})
    with pytest.raises(LfsError, match="校验不一致"):
        client(server).download(oid_of(data), len(data) + 1, tmp_path / "out")


def test_download_of_an_unknown_object_names_the_reason(tmp_path: Path) -> None:
    with pytest.raises(LfsError, match="不可用.*Object does not exist"):
        client(Server()).download(oid_of(b"nope"), 4, tmp_path / "out")


@pytest.mark.parametrize(
    ("status", "message"),
    [(401, "认证失败"), (403, "关闭了 LFS"), (404, "不存在"), (502, "HTTP 502")],
)
def test_http_errors_become_readable_lfs_errors(status: int, message: str) -> None:
    c = LfsClient(REPO, TOKEN, transport=httpx.MockTransport(lambda r: httpx.Response(status)))
    with pytest.raises(LfsError, match=message):
        c.missing({oid_of(b"a"): 1})


def test_an_object_level_error_in_a_batch_is_raised() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        oid = json.loads(request.content)["objects"][0]["oid"]
        return httpx.Response(
            200,
            json={
                "objects": [{"oid": oid, "size": 1, "error": {"code": 422, "message": "bad size"}}]
            },
        )

    c = LfsClient(REPO, TOKEN, transport=httpx.MockTransport(handler))
    with pytest.raises(LfsError, match="bad size"):
        c.missing({oid_of(b"a"): 1})


def test_network_errors_become_lfs_errors(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    c = LfsClient(REPO, TOKEN, transport=httpx.MockTransport(handler))
    with pytest.raises(LfsError, match="batch 请求失败"):
        c.missing({oid_of(b"a"): 1})
    with pytest.raises(LfsError):
        c.download(oid_of(b"a"), 1, tmp_path / "x")


def test_the_token_never_appears_in_error_messages(tmp_path: Path) -> None:
    c = LfsClient(REPO, TOKEN, transport=httpx.MockTransport(lambda r: httpx.Response(401)))
    with pytest.raises(LfsError) as exc:
        c.missing({oid_of(b"a"): 1})
    assert TOKEN not in str(exc.value) and BASIC not in str(exc.value)


# -- transfer --------------------------------------------------------------------------------


def test_transfer_copies_only_what_the_target_lacks(tmp_path: Path) -> None:
    objs = {b"one": oid_of(b"one"), b"two": oid_of(b"two"), b"three": oid_of(b"three")}
    source = FakeLfs({oid: data for data, oid in objs.items()})
    target = FakeLfs({objs[b"two"]: b"two"})
    sizes = {oid: len(data) for data, oid in objs.items()}
    stats = transfer(sizes, source, target, tmp_path / "tmp")
    assert (stats.needed, stats.transferred, stats.bytes) == (3, 2, len(b"one") + len(b"three"))
    assert set(target.objects) == set(objs.values())
    assert sorted(source.downloads) == sorted([objs[b"one"], objs[b"three"]])
    assert list((tmp_path / "tmp").iterdir()) == []


def test_transfer_with_nothing_to_do_touches_nothing(tmp_path: Path) -> None:
    assert transfer({}, FakeLfs(), FakeLfs(), tmp_path / "tmp").transferred == 0
    assert not (tmp_path / "tmp").exists()


def test_transfer_cleans_up_temp_files_when_it_fails(tmp_path: Path) -> None:
    oid = oid_of(b"gone")
    source = FakeLfs()  # does not have the object
    with pytest.raises(LfsError):
        transfer({oid: 4}, source, FakeLfs(), tmp_path / "tmp")
    assert list((tmp_path / "tmp").iterdir()) == []


def test_download_failures_are_lfs_errors(tmp_path: Path) -> None:
    oid = oid_of(b"data")

    def batch_ok(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/batch"):
            action = {"href": "http://gl.example/g/p.git/gitlab-lfs/objects/" + oid, "header": {}}
            return httpx.Response(
                200, json={"objects": [{"oid": oid, "size": 4, "actions": {"download": action}}]}
            )
        raise httpx.ReadError("connection reset")

    c = LfsClient(REPO, TOKEN, transport=httpx.MockTransport(batch_ok))
    with pytest.raises(LfsError, match="下载 LFS 对象.*失败"):
        c.download(oid, 4, tmp_path / "x")

    def get_500(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/batch"):
            return batch_ok(request)
        return httpx.Response(500)

    c = LfsClient(REPO, TOKEN, transport=httpx.MockTransport(get_500))
    with pytest.raises(LfsError, match="HTTP 500"):
        c.download(oid, 4, tmp_path / "x")


def test_a_download_without_an_action_is_an_error(tmp_path: Path) -> None:
    oid = oid_of(b"data")
    handler = lambda r: httpx.Response(200, json={"objects": [{"oid": oid, "size": 4}]})  # noqa: E731
    c = LfsClient(REPO, TOKEN, transport=httpx.MockTransport(handler))
    with pytest.raises(LfsError, match="没有下载地址"):
        c.download(oid, 4, tmp_path / "x")


def test_an_upload_that_loses_the_connection_is_an_lfs_error(tmp_path: Path) -> None:
    data = b"abc"
    oid = oid_of(data)
    path = tmp_path / "obj"
    path.write_bytes(data)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/batch"):
            action = {"href": f"http://gl.example/g/p.git/gitlab-lfs/objects/{oid}/3", "header": {}}
            return httpx.Response(
                200, json={"objects": [{"oid": oid, "size": 3, "actions": {"upload": action}}]}
            )
        raise httpx.WriteError("broken pipe")

    c = LfsClient(REPO, TOKEN, transport=httpx.MockTransport(handler))
    with pytest.raises(LfsError, match="上传 LFS 对象.*失败"):
        c.upload(oid, 3, path)
    c.close()
