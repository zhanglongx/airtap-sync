"""Git LFS: pointer parsing and a minimal batch-API client (basic transfer adapter).

The program does not use the ``git lfs`` command: with ``http.extraHeader`` its uploads get two
``Authorization`` headers and are refused, with a credential helper a bad token makes it retry
forever, and ``git lfs fetch`` cannot fetch by object id. See docs/m1-verification.md.

Flow for the objects a push needs (``transfer``): ask the target which of them it lacks, then
stream only those from the source to the target through a temporary file.
"""

import base64
import hashlib
import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx

log = logging.getLogger(__name__)

BATCH_SIZE = 100  # objects per batch request, like git-lfs
_POINTER_RE = re.compile(
    rb"\Aversion https://git-lfs\.github\.com/spec/v1\r?\n"
    rb"oid sha256:([0-9a-f]{64})\r?\n"
    rb"size (\d+)\r?\n"
)
_CHUNK = 1 << 20


class LfsError(Exception):
    """An LFS transfer failed."""


@dataclass(frozen=True, slots=True)
class LfsPointer:
    oid: str
    size: int


def parse_pointer(data: bytes) -> LfsPointer | None:
    """The object a Git LFS pointer file refers to, or None if ``data`` is not a pointer."""
    match = _POINTER_RE.match(data)
    if match is None:
        return None
    return LfsPointer(match.group(1).decode("ascii"), int(match.group(2)))


def pointers_in(blobs: Mapping[str, bytes]) -> dict[str, int]:
    """``{oid: size}`` of every LFS pointer among the given blobs."""
    found: dict[str, int] = {}
    for data in blobs.values():
        pointer = parse_pointer(data)
        if pointer is not None:
            found[pointer.oid] = pointer.size
    return found


class LfsEndpoint(Protocol):
    """One project's LFS storage on one side."""

    def missing(self, objects: Mapping[str, int]) -> set[str]:
        """Object ids from ``objects`` that this endpoint does not have yet."""
        ...

    def download(self, oid: str, size: int, dest: Path) -> None:
        """Write the object to ``dest`` (verifying its checksum)."""
        ...

    def upload(self, oid: str, size: int, path: Path) -> None:
        """Store the object from ``path``."""
        ...


@dataclass(frozen=True, slots=True)
class TransferStats:
    needed: int  # objects the new commits refer to
    transferred: int  # objects that really had to be copied
    bytes: int


def transfer(
    objects: Mapping[str, int], source: LfsEndpoint, target: LfsEndpoint, tmp_dir: Path
) -> TransferStats:
    """Copy the objects the target lacks from ``source`` to ``target``, one at a time."""
    if not objects:
        return TransferStats(0, 0, 0)
    need = sorted(target.missing(objects))
    tmp_dir.mkdir(parents=True, exist_ok=True)
    total = 0
    for oid in need:
        size = objects[oid]
        tmp = tmp_dir / f"{oid}.part"
        try:
            source.download(oid, size, tmp)
            target.upload(oid, size, tmp)
        finally:
            tmp.unlink(missing_ok=True)
        total += size
        log.info("LFS 对象 %s（%d 字节）已传输", oid[:12], size)
    return TransferStats(len(objects), len(need), total)


class LfsClient:
    """LFS batch API of one GitLab project (``<project>.git/info/lfs``)."""

    def __init__(
        self,
        repo_url: str,
        token: str,
        *,
        proxy: str | None = None,
        timeout: float = 300.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base = repo_url.rstrip("/") + "/info/lfs"
        credentials = base64.b64encode(f"oauth2:{token}".encode()).decode("ascii")
        self._auth = f"Basic {credentials}"
        self._http = httpx.Client(
            timeout=httpx.Timeout(timeout, connect=30.0),
            trust_env=False,
            proxy=proxy,
            transport=transport,
            headers={
                "Accept": "application/vnd.git-lfs+json",
                "Content-Type": "application/vnd.git-lfs+json",
            },
        )
        self._pending_uploads: dict[str, dict[str, Any]] = {}

    def close(self) -> None:
        self._http.close()

    def _batch(self, operation: str, objects: Mapping[str, int]) -> dict[str, dict[str, Any]]:
        body = {
            "operation": operation,
            "transfers": ["basic"],
            "objects": [{"oid": oid, "size": size} for oid, size in objects.items()],
        }
        try:
            response = self._http.post(
                f"{self._base}/objects/batch", json=body, headers={"Authorization": self._auth}
            )
        except httpx.TransportError as exc:
            raise LfsError(f"LFS batch 请求失败：{exc or type(exc).__name__}") from exc
        if response.status_code == 401:
            raise LfsError("LFS 认证失败（令牌错误或已失效）")
        if response.status_code == 403:
            raise LfsError(
                "LFS 访问被拒绝：该工程可能关闭了 LFS，或同步账号权限不足（403 Access forbidden）"
            )
        if response.status_code == 404:
            raise LfsError("LFS 端点不存在（工程路径不对，或该实例没有启用 LFS）")
        if not response.is_success:
            raise LfsError(f"LFS batch 请求返回 HTTP {response.status_code}")
        return {o["oid"]: o for o in response.json().get("objects", [])}

    def missing(self, objects: Mapping[str, int]) -> set[str]:
        """Ask the server which objects it lacks (batch ``upload``): those come with an action."""
        missing: set[str] = set()
        items = list(objects.items())
        for start in range(0, len(items), BATCH_SIZE):
            answer = self._batch("upload", dict(items[start : start + BATCH_SIZE]))
            for oid, obj in answer.items():
                if "error" in obj:
                    raise LfsError(
                        f"LFS 对象 {oid[:12]}：{obj['error'].get('message', obj['error'])}"
                    )
                action = obj.get("actions", {}).get("upload")
                if action is not None:  # no action means the server already has it
                    missing.add(oid)
                    self._pending_uploads[oid] = action
        return missing

    def download(self, oid: str, size: int, dest: Path) -> None:
        obj = self._batch("download", {oid: size}).get(oid)
        if obj is None or "error" in obj:
            detail = (obj or {}).get("error", {}).get("message", "服务器没有返回该对象")
            raise LfsError(f"LFS 对象 {oid[:12]} 在源端不可用：{detail}")
        action = obj.get("actions", {}).get("download")
        if action is None:
            raise LfsError(f"LFS 对象 {oid[:12]} 在源端没有下载地址")
        digest = hashlib.sha256()
        written = 0
        try:
            with (
                self._http.stream("GET", action["href"], headers=action.get("header", {})) as resp,
                open(dest, "wb") as out,
            ):
                if not resp.is_success:
                    raise LfsError(f"下载 LFS 对象 {oid[:12]} 失败：HTTP {resp.status_code}")
                for chunk in resp.iter_bytes(_CHUNK):
                    digest.update(chunk)
                    written += len(chunk)
                    out.write(chunk)
        except httpx.TransportError as exc:
            raise LfsError(f"下载 LFS 对象 {oid[:12]} 失败：{exc or type(exc).__name__}") from exc
        if digest.hexdigest() != oid or written != size:
            raise LfsError(f"LFS 对象 {oid[:12]} 下载后校验不一致（大小 {written}/{size}）")

    def upload(self, oid: str, size: int, path: Path) -> None:
        action = self._pending_uploads.pop(oid, None)
        if action is None:  # missing() was not asked first: ask now
            if oid not in self.missing({oid: size}):
                return  # the server has it
            action = self._pending_uploads.pop(oid)
        # The action's own headers already carry the Authorization header: never add a second.
        headers = {**action.get("header", {}), "Content-Length": str(size)}
        try:
            with open(path, "rb") as source:
                response = self._http.put(
                    action["href"], content=_iter_file(source), headers=headers
                )
        except httpx.TransportError as exc:
            raise LfsError(f"上传 LFS 对象 {oid[:12]} 失败：{exc or type(exc).__name__}") from exc
        if not response.is_success:
            raise LfsError(f"上传 LFS 对象 {oid[:12]} 失败：HTTP {response.status_code}")


def _iter_file(source: Any) -> Iterable[bytes]:
    while chunk := source.read(_CHUNK):
        yield chunk
