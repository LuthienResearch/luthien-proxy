"""Tests for docker/run-migrations.sh waiting for the database."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.timeout(10)

SCRIPT = Path(__file__).resolve().parents[3] / "docker" / "run-migrations.sh"
CONNECTION_ERROR = "psql: error: server does not support SSL, but SSL was required"


def _write_executable(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/sh\n{body}")
    path.chmod(0o755)


def run_with_database(tmp_path: Path, pg_isready_statuses: list[int]) -> tuple[subprocess.CompletedProcess[str], int]:
    """Run the script with pg_isready answering the given statuses in turn (the last one repeats).

    The fake clock moves 10 s each time the script reads it.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "pg_isready_calls"
    calls.write_text("0")
    clock = tmp_path / "clock"
    clock.write_text("1000")
    _write_executable(
        bin_dir / "pg_isready",
        f'read calls < "{calls}"\n'
        "calls=$((calls + 1))\n"
        f'echo "$calls" > "{calls}"\n'
        f"set -- {' '.join(str(status) for status in pg_isready_statuses)}\n"
        'index=$calls; [ "$index" -gt "$#" ] && index=$#\n'
        'eval "status=\\${$index}"\n'
        'echo "db:5432 - status $status"\n'
        'exit "$status"\n',
    )
    _write_executable(bin_dir / "psql", f'echo "{CONNECTION_ERROR}" >&2\nexit 2\n')
    _write_executable(bin_dir / "date", f'read now < "{clock}"\necho $((now + 10)) > "{clock}"\necho "$now"\n')
    _write_executable(bin_dir / "sleep", "exit 0\n")
    result = subprocess.run(
        ["sh", str(SCRIPT)],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "MIGRATIONS_DIR": str(tmp_path), "PGHOST": "db"},
        capture_output=True,
        text=True,
        timeout=10,
    )
    return result, int(calls.read_text())


def test_gives_up_after_60_seconds_with_the_connection_error(tmp_path: Path) -> None:
    result, pg_isready_calls = run_with_database(tmp_path, [2])

    assert result.returncode == 1
    assert "Database still not ready after 60s" in result.stderr
    assert CONNECTION_ERROR in result.stderr
    assert "Database is ready" not in result.stdout
    assert pg_isready_calls == 6


def test_invalid_connection_settings_fail_at_once(tmp_path: Path) -> None:
    result, pg_isready_calls = run_with_database(tmp_path, [3])

    assert result.returncode == 1
    assert "connection settings are invalid" in result.stderr
    assert CONNECTION_ERROR in result.stderr
    assert pg_isready_calls == 1


@pytest.mark.parametrize("waiting_status", [1, 2])
def test_keeps_waiting_until_the_database_is_ready(tmp_path: Path, waiting_status: int) -> None:
    result, pg_isready_calls = run_with_database(tmp_path, [waiting_status, waiting_status, 0])

    assert "Database is ready" in result.stdout
    assert result.stdout.count("Waiting for database") == 2
    assert pg_isready_calls == 3
