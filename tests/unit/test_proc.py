import sys

import pytest

from airtap_sync.core.proc import ProcError, ProcTimeoutError, run

PY = sys.executable


def test_captures_stdout_and_stderr() -> None:
    result = run([PY, "-c", "import sys; print('out'); print('err', file=sys.stderr)"])
    assert result.returncode == 0
    assert result.stdout.strip() == "out"
    assert result.stderr.strip() == "err"


def test_invalid_utf8_is_replaced_not_raised() -> None:
    code = "import sys; sys.stdout.buffer.write(b'ok \\xff\\xfe done')"
    result = run([PY, "-c", code])
    assert result.stdout.startswith("ok ")
    assert result.stdout.endswith(" done")
    assert "�" in result.stdout


def test_utf8_text_round_trips() -> None:
    code = "import sys; sys.stdout.buffer.write('中文'.encode('utf-8'))"
    assert run([PY, "-c", code]).stdout == "中文"


def test_nonzero_exit_raises_with_stderr_tail() -> None:
    with pytest.raises(ProcError) as exc:
        run([PY, "-c", "import sys; print('boom', file=sys.stderr); sys.exit(3)"])
    assert exc.value.result.returncode == 3
    assert "boom" in str(exc.value)


def test_check_false_returns_result() -> None:
    result = run([PY, "-c", "import sys; sys.exit(3)"], check=False)
    assert result.returncode == 3


def test_extra_env_is_merged_over_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIRTAP_BASE", "base")
    code = "import os; print(os.environ['AIRTAP_BASE'], os.environ['AIRTAP_EXTRA'])"
    result = run([PY, "-c", code], env={"AIRTAP_EXTRA": "extra"})
    assert result.stdout.strip() == "base extra"


def test_stdin_is_closed_by_default() -> None:
    result = run([PY, "-c", "import sys; print(repr(sys.stdin.read()))"], timeout=10)
    assert result.stdout.strip() == "''"


def test_input_is_passed_to_stdin() -> None:
    result = run([PY, "-c", "import sys; print(sys.stdin.read().upper())"], input=b"abc")
    assert result.stdout.strip() == "ABC"


def test_timeout_kills_and_raises() -> None:
    with pytest.raises(ProcTimeoutError):
        run([PY, "-c", "import time; time.sleep(30)"], timeout=0.5)


def test_a_frozen_bundle_does_not_leak_its_library_path_to_children(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEIxyz")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/lib/custom")
    code = "import os; print(os.environ.get('LD_LIBRARY_PATH'))"
    assert run([PY, "-c", code]).stdout.strip() == "/usr/lib/custom"

    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG")  # the user had none: the child gets none either
    assert run([PY, "-c", code]).stdout.strip() == "None"


def test_a_normal_python_process_keeps_its_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/keep/me")
    code = "import os; print(os.environ.get('LD_LIBRARY_PATH'))"
    assert run([PY, "-c", code]).stdout.strip() == "/keep/me"
