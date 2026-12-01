import os
from pathlib import Path

import pytest

from airtap_sync.core.lock import InstanceLock, InstanceLockError


def test_second_acquire_fails_and_names_holder(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "airtap-sync.lock"
    with InstanceLock(path):
        with pytest.raises(InstanceLockError) as exc:
            InstanceLock(path).acquire()
        assert str(os.getpid()) in str(exc.value)


def test_lock_is_released_on_exit(tmp_path: Path) -> None:
    path = tmp_path / "airtap-sync.lock"
    with InstanceLock(path):
        pass
    with InstanceLock(path):
        pass


def test_release_is_idempotent(tmp_path: Path) -> None:
    lock = InstanceLock(tmp_path / "airtap-sync.lock")
    lock.acquire()
    lock.release()
    lock.release()


def test_acquire_twice_on_same_object_is_a_bug(tmp_path: Path) -> None:
    lock = InstanceLock(tmp_path / "airtap-sync.lock")
    with lock:
        with pytest.raises(RuntimeError):
            lock.acquire()
