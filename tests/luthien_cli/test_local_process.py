"""Tests for local_process module."""

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from luthien_cli.local_process import (
    GATEWAY_MODULE,
    _linux_start_ticks,
    _parse_env_value,
    _process_start_time,
    gateway_log_path,
    is_gateway_running,
    start_gateway,
    stop_gateway,
    write_gateway_pid,
)

SLEEP_SCRIPT = "import time; time.sleep(60)"
GATEWAY_WITH_CHILD_SCRIPT = (
    "import subprocess, sys, time; "
    "child = subprocess.Popen(['sleep', '60']); "
    "open(sys.argv[1], 'w').write(str(child.pid)); "
    "time.sleep(60)"
)


@pytest.fixture
def spawn():
    processes = []

    def _spawn(*args: str, new_session: bool = True) -> subprocess.Popen:
        process = subprocess.Popen([sys.executable, "-c", *args], start_new_session=new_session)
        threading.Thread(target=process.wait, daemon=True).start()
        processes.append(process)
        return process

    yield _spawn
    for process in processes:
        with contextlib.suppress(OSError):
            process.kill()


def _is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return not _is_zombie(pid)


def _is_zombie(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rpartition(")")[2].split()[0] == "Z"


def _wait_until_dead(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _is_alive(pid):
            return True
        time.sleep(0.05)
    return False


def _wait_for_file(path: Path, timeout: float = 5.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.read_text():
            return path.read_text()
        time.sleep(0.05)
    raise TimeoutError(f"{path} was not written")


# === _parse_env_value ===


def test_parse_env_value_plain():
    assert _parse_env_value("hello") == "hello"


def test_parse_env_value_double_quoted():
    assert _parse_env_value('"hello world"') == "hello world"


def test_parse_env_value_single_quoted():
    assert _parse_env_value("'hello world'") == "hello world"


def test_parse_env_value_mismatched_quotes():
    assert _parse_env_value("\"hello'") == "\"hello'"


def test_parse_env_value_empty():
    assert _parse_env_value("") == ""


# === is_gateway_running ===


def test_is_gateway_running_no_pid_file(tmp_path):
    assert is_gateway_running(str(tmp_path)) is None


def test_is_gateway_running_invalid_pid_file(tmp_path):
    (tmp_path / "gateway.pid").write_text("not-a-number")
    assert is_gateway_running(str(tmp_path)) is None


def test_is_gateway_running_stale_pid(tmp_path):
    (tmp_path / "gateway.pid").write_text("99999999\n12345")
    result = is_gateway_running(str(tmp_path))
    assert result is None
    assert not (tmp_path / "gateway.pid").exists()


def test_is_gateway_running_alive(tmp_path, spawn):
    gateway = spawn(SLEEP_SCRIPT)
    write_gateway_pid(str(tmp_path), gateway.pid)
    assert is_gateway_running(str(tmp_path)) == gateway.pid


def test_write_gateway_pid_records_start_time(tmp_path, spawn):
    gateway = spawn(SLEEP_SCRIPT)
    write_gateway_pid(str(tmp_path), gateway.pid)
    start_time = _process_start_time(gateway.pid)
    assert start_time
    assert (tmp_path / "gateway.pid").read_text() == f"{gateway.pid}\n{start_time}"


def test_is_gateway_running_after_timezone_and_locale_change(tmp_path, spawn, monkeypatch):
    gateway = spawn(SLEEP_SCRIPT)
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    monkeypatch.setenv("LC_ALL", "fr_FR.UTF-8")
    write_gateway_pid(str(tmp_path), gateway.pid)
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    monkeypatch.setenv("LC_ALL", "ja_JP.UTF-8")
    assert is_gateway_running(str(tmp_path)) == gateway.pid


def test_write_gateway_pid_without_start_time_writes_pid_only(tmp_path):
    with patch("luthien_cli.local_process._process_start_time", return_value=None):
        write_gateway_pid(str(tmp_path), 12345)
    assert (tmp_path / "gateway.pid").read_text() == "12345"


def test_is_gateway_running_reused_pid_is_not_the_gateway(tmp_path, spawn):
    unrelated = spawn(SLEEP_SCRIPT)
    (tmp_path / "gateway.pid").write_text(f"{unrelated.pid}\nstart time of an earlier process")
    assert is_gateway_running(str(tmp_path)) is None
    assert not (tmp_path / "gateway.pid").exists()
    assert _is_alive(unrelated.pid)


def test_is_gateway_running_start_time_unreadable_is_not_the_gateway(tmp_path, spawn):
    gateway = spawn(SLEEP_SCRIPT)
    write_gateway_pid(str(tmp_path), gateway.pid)
    with patch("luthien_cli.local_process._process_start_time", return_value=None):
        assert is_gateway_running(str(tmp_path)) is None


def test_is_gateway_running_not_a_process_group_leader(tmp_path, spawn):
    process = spawn(SLEEP_SCRIPT, new_session=False)
    write_gateway_pid(str(tmp_path), process.pid)
    assert is_gateway_running(str(tmp_path)) is None


def test_is_gateway_running_legacy_pid_file_of_gateway(tmp_path, spawn):
    gateway = spawn(SLEEP_SCRIPT, "-m", GATEWAY_MODULE, "--local")
    (tmp_path / "gateway.pid").write_text(str(gateway.pid))
    assert is_gateway_running(str(tmp_path)) == gateway.pid


def test_is_gateway_running_legacy_pid_file_of_unrelated_process(tmp_path, spawn):
    unrelated = spawn(SLEEP_SCRIPT)
    (tmp_path / "gateway.pid").write_text(str(unrelated.pid))
    assert is_gateway_running(str(tmp_path)) is None
    assert not (tmp_path / "gateway.pid").exists()


@pytest.mark.parametrize(
    "args",
    [
        (GATEWAY_MODULE,),
        ("grep", "-r", GATEWAY_MODULE),
        ("tail -f luthien_proxy.main.log",),
        ("-m", "luthien_proxy.main.log"),
        ("-m", "luthien_proxy"),
    ],
)
def test_is_gateway_running_legacy_pid_file_of_process_that_only_mentions_the_module(tmp_path, spawn, args):
    unrelated = spawn(SLEEP_SCRIPT, *args)
    (tmp_path / "gateway.pid").write_text(str(unrelated.pid))
    assert is_gateway_running(str(tmp_path)) is None
    assert _is_alive(unrelated.pid)


def test_is_gateway_running_legacy_pid_file_without_ps(tmp_path, spawn):
    gateway = spawn(SLEEP_SCRIPT, "-m", GATEWAY_MODULE, "--local")
    (tmp_path / "gateway.pid").write_text(str(gateway.pid))
    with patch("luthien_cli.local_process.subprocess.run", side_effect=FileNotFoundError("ps")):
        assert is_gateway_running(str(tmp_path)) is None


@pytest.mark.parametrize("content", ["0", "-1", "0\nstarted", "-1\nstarted"])
def test_stop_gateway_never_signals_pid_values_that_mean_many_processes(tmp_path, content):
    (tmp_path / "gateway.pid").write_text(content)
    with patch("luthien_cli.local_process.os.killpg") as mock_killpg:
        assert stop_gateway(str(tmp_path)) is False
    mock_killpg.assert_not_called()


def test_linux_start_ticks_reads_field_after_command_with_spaces_and_parens():
    stat = "4242 (gate way) (x) S 1 4242 4242 0 -1 4194560 1 0 0 0 0 0 0 0 20 0 1 0 987654 1000 100"
    with patch.object(Path, "read_text", return_value=stat):
        assert _linux_start_ticks(4242) == "987654"


def test_linux_start_ticks_missing_process():
    with patch.object(Path, "read_text", side_effect=FileNotFoundError):
        assert _linux_start_ticks(4242) is None


def test_linux_start_ticks_truncated_stat():
    with patch.object(Path, "read_text", return_value="4242 (gateway) S 1"):
        assert _linux_start_ticks(4242) is None


# === start_gateway ===


def test_start_gateway_already_running(tmp_path):
    with patch("luthien_cli.local_process.is_gateway_running", return_value=42):
        pid = start_gateway(str(tmp_path))
    assert pid == 42


def test_start_gateway_missing_venv(tmp_path):
    with (
        patch("luthien_cli.local_process.is_gateway_running", return_value=None),
        patch("luthien_cli.local_process._venv_python", return_value="/nonexistent/python"),
    ):
        with pytest.raises(RuntimeError, match="Gateway venv not found"):
            start_gateway(str(tmp_path))


def test_start_gateway_windows_fails(tmp_path):
    with (
        patch("luthien_cli.local_process._is_unix", return_value=False),
        patch("luthien_cli.local_process.is_gateway_running", return_value=None),
    ):
        with pytest.raises(RuntimeError, match="Windows"):
            start_gateway(str(tmp_path))


def test_start_gateway_success(tmp_path):
    venv_python = tmp_path / "venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.touch()

    mock_proc = MagicMock()
    mock_proc.pid = 54321

    with (
        patch("luthien_cli.local_process.is_gateway_running", return_value=None),
        patch("luthien_cli.local_process._venv_python", return_value=str(venv_python)),
        patch("luthien_cli.local_process.subprocess.Popen", return_value=mock_proc),
        patch("luthien_cli.local_process._is_unix", return_value=True),
        patch("luthien_cli.local_process._process_start_time", return_value="started"),
    ):
        pid = start_gateway(str(tmp_path), port=9000)

    assert pid == 54321
    assert (tmp_path / "gateway.pid").read_text() == "54321\nstarted"


def test_start_gateway_loads_env_file(tmp_path):
    venv_python = tmp_path / "venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.touch()

    (tmp_path / ".env").write_text('KEY1=value1\nKEY2="quoted value"\n# comment\n\n')

    mock_proc = MagicMock()
    mock_proc.pid = 100
    captured_env = {}

    def capture_popen(*args, **kwargs):
        captured_env.update(kwargs.get("env", {}))
        return mock_proc

    with (
        patch("luthien_cli.local_process.is_gateway_running", return_value=None),
        patch("luthien_cli.local_process._venv_python", return_value=str(venv_python)),
        patch("luthien_cli.local_process.subprocess.Popen", side_effect=capture_popen),
        patch("luthien_cli.local_process._is_unix", return_value=True),
        patch("luthien_cli.local_process._process_start_time", return_value="started"),
    ):
        start_gateway(str(tmp_path))

    assert captured_env["KEY1"] == "value1"
    assert captured_env["KEY2"] == "quoted value"


# === stop_gateway ===


def test_stop_gateway_not_running(tmp_path):
    with patch("luthien_cli.local_process.is_gateway_running", return_value=None):
        result = stop_gateway(str(tmp_path))
    assert result is False


def test_stop_gateway_sends_sigterm(tmp_path):
    (tmp_path / "gateway.pid").write_text("12345")

    with (
        patch("luthien_cli.local_process.is_gateway_running", return_value=12345),
        patch("luthien_cli.local_process.os.killpg") as mock_killpg,
    ):
        mock_killpg.side_effect = [None, OSError("no such process group")]
        result = stop_gateway(str(tmp_path))

    assert result is True
    mock_killpg.assert_any_call(12345, signal.SIGTERM)
    assert not (tmp_path / "gateway.pid").exists()


def test_stop_gateway_escalates_to_sigkill(tmp_path):
    with (
        patch("luthien_cli.local_process.is_gateway_running", return_value=12345),
        patch("luthien_cli.local_process.os.killpg") as mock_killpg,
        patch("luthien_cli.local_process.time.sleep"),
    ):
        stop_gateway(str(tmp_path))

    assert mock_killpg.call_args_list[-1].args == (12345, signal.SIGKILL)


def test_stop_gateway_with_console(tmp_path):
    console = MagicMock()
    with (
        patch("luthien_cli.local_process.is_gateway_running", return_value=12345),
        patch("luthien_cli.local_process.os.killpg", side_effect=[None, OSError]),
    ):
        stop_gateway(str(tmp_path), console=console)
    console.print.assert_called()


def test_stop_gateway_leaves_process_that_reused_the_pid(tmp_path, spawn):
    unrelated = spawn(SLEEP_SCRIPT)
    (tmp_path / "gateway.pid").write_text(f"{unrelated.pid}\nstart time of an earlier process")

    assert stop_gateway(str(tmp_path)) is False
    assert _is_alive(unrelated.pid)


def test_stop_gateway_leaves_unrelated_process_in_legacy_pid_file(tmp_path, spawn):
    unrelated = spawn(SLEEP_SCRIPT)
    (tmp_path / "gateway.pid").write_text(str(unrelated.pid))

    assert stop_gateway(str(tmp_path)) is False
    assert _is_alive(unrelated.pid)


def test_stop_gateway_stops_gateway_and_its_children(tmp_path, spawn):
    child_pid_file = tmp_path / "child.pid"
    gateway = spawn(GATEWAY_WITH_CHILD_SCRIPT, str(child_pid_file))
    child_pid = int(_wait_for_file(child_pid_file))
    write_gateway_pid(str(tmp_path), gateway.pid)

    assert stop_gateway(str(tmp_path)) is True
    assert _wait_until_dead(gateway.pid)
    assert _wait_until_dead(child_pid)
    assert not (tmp_path / "gateway.pid").exists()


def test_stop_gateway_stops_gateway_from_legacy_pid_file(tmp_path, spawn):
    gateway = spawn(SLEEP_SCRIPT, "-m", GATEWAY_MODULE, "--local")
    (tmp_path / "gateway.pid").write_text(str(gateway.pid))

    assert stop_gateway(str(tmp_path)) is True
    assert _wait_until_dead(gateway.pid)


# === gateway_log_path ===


def test_gateway_log_path(tmp_path):
    path = gateway_log_path(str(tmp_path))
    assert path.name == "gateway.log"
    assert str(tmp_path) in str(path)
