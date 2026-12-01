"""Single-instance lock based on OS file locks.

The OS drops the lock when the process dies, so a crash never leaves a stale
lock behind. Byte 0 of the file is the lock byte; the holder's PID is written
after it, as Windows byte-range locks would otherwise block readers of byte 0.
"""

import os
import sys
from pathlib import Path
from types import TracebackType
from typing import Self

_LOCK_BYTE = 1  # bytes reserved at the start of the file; the PID text follows
_PID_WIDTH = 20

if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, _LOCK_BYTE)

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, _LOCK_BYTE)

else:
    import fcntl

    def _try_lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class InstanceLockError(RuntimeError):
    """Another process holds the lock."""


class InstanceLock:
    def __init__(self, path: str | os.PathLike[str]) -> None:
        self._path = Path(path)
        self._fd: int | None = None

    def acquire(self) -> None:
        if self._fd is not None:
            raise RuntimeError("lock already held by this object")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            _try_lock(fd)
        except OSError as exc:
            holder = self._read_holder(fd)
            os.close(fd)
            who = f"（PID {holder}）" if holder else ""
            raise InstanceLockError(f"另一个 airtap-sync 实例正在运行{who}：{self._path}") from exc
        # Fixed width, so a shorter PID fully overwrites a longer one without truncating.
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, b"\0" + f"{os.getpid():<{_PID_WIDTH}}".encode("ascii"))
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            _unlock(fd)
        finally:
            os.close(fd)

    @staticmethod
    def _read_holder(fd: int) -> str:
        try:
            os.lseek(fd, _LOCK_BYTE, os.SEEK_SET)
            return os.read(fd, _PID_WIDTH).decode("ascii", errors="ignore").strip()
        except OSError:
            return ""

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()
