"""Subprocess wrapper: raw bytes in/out, tolerant UTF-8 decoding, timeouts.

Output is read as bytes and decoded as UTF-8 with replacement, so that the
console code page on Windows can never make a git call crash.
"""

import logging
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

_STDERR_TAIL = 2000  # characters of stderr kept in error messages


@dataclass(frozen=True, slots=True)
class ProcResult:
    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    # Raw output; only filled when ``binary=True`` (then ``stdout`` is empty).
    stdout_bytes: bytes = b""


class ProcError(Exception):
    """The command exited with a non-zero status."""

    def __init__(self, result: ProcResult) -> None:
        self.result = result
        tail = result.stderr.strip()[-_STDERR_TAIL:]
        super().__init__(
            f"命令执行失败（退出码 {result.returncode}）：{' '.join(result.args)}\n{tail}".rstrip()
        )


class ProcTimeoutError(Exception):
    """The command did not finish within the timeout and was killed."""

    def __init__(self, args: Sequence[str], timeout: float) -> None:
        self.args_ = tuple(args)
        self.timeout = timeout
        super().__init__(f"命令超时（{timeout:g} 秒）：{' '.join(args)}")


def _base_environ() -> dict[str, str]:
    """The environment child processes start from.

    A PyInstaller bundle on Linux/macOS points the loader at its own bundled libraries; git and
    friends must not pick those up, so the original values (saved by the bootloader) are restored.
    """
    env = dict(os.environ)
    if getattr(sys, "frozen", False):
        for name in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
            original = env.pop(f"{name}_ORIG", None)
            if original is None:
                env.pop(name, None)
            else:
                env[name] = original
    return env


def run(
    args: Sequence[str | os.PathLike[str]],
    *,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    check: bool = True,
    input: bytes | None = None,
    binary: bool = False,
) -> ProcResult:
    """Run a command and capture its output.

    ``env`` holds extra variables that are merged over the current environment.
    It is never logged, so it is the right place for credentials. stdin is
    closed unless ``input`` is given, so a program can never block on a prompt. With
    ``binary`` the output is returned undecoded in ``stdout_bytes``.
    Raises ``ProcError`` on a non-zero exit when ``check`` is set and
    ``ProcTimeoutError`` when the timeout expires.
    """
    argv = [os.fspath(a) for a in args]
    full_env = {**_base_environ(), **(env or {})}
    log.debug("run: %s (cwd=%s)", " ".join(argv), Path(cwd) if cwd else os.getcwd())
    try:
        completed = subprocess.run(
            argv,
            cwd=cwd,
            env=full_env,
            input=input,
            stdin=None if input is not None else subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        assert timeout is not None
        raise ProcTimeoutError(argv, timeout) from exc
    result = ProcResult(
        args=tuple(argv),
        returncode=completed.returncode,
        stdout="" if binary else completed.stdout.decode("utf-8", errors="replace"),
        stderr=completed.stderr.decode("utf-8", errors="replace"),
        stdout_bytes=completed.stdout if binary else b"",
    )
    if check and result.returncode != 0:
        raise ProcError(result)
    return result
