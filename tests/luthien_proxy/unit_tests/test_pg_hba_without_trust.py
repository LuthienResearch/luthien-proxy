"""Tests for docker/pg_hba_without_trust.py."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "docker" / "pg_hba_without_trust.py"

_spec = importlib.util.spec_from_file_location("pg_hba_without_trust", SCRIPT)
assert _spec and _spec.loader
pg_hba_without_trust = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pg_hba_without_trust)

without_trust = pg_hba_without_trust.without_trust

INITDB_DEFAULT = """\
# TYPE  DATABASE        USER            ADDRESS                 METHOD

# "local" is for Unix domain socket connections only
local   all             all                                     trust
# IPv4 local connections:
host    all             all             127.0.0.1/32            trust
# IPv6 local connections:
host    all             all             ::1/128                 trust
local   replication     all                                     trust
host    replication     all             127.0.0.1/32            trust
host    replication     all             ::1/128                 trust
host all all 127.0.0.1/32 md5
host all all ::1/128 md5
"""

INITDB_DEFAULT_WITHOUT_TRUST = """\
# TYPE  DATABASE        USER            ADDRESS                 METHOD

# "local" is for Unix domain socket connections only
local   all             all                                     peer
# IPv4 local connections:
host    all             all             127.0.0.1/32            scram-sha-256
# IPv6 local connections:
host    all             all             ::1/128                 scram-sha-256
local   replication     all                                     peer
host    replication     all             127.0.0.1/32            scram-sha-256
host    replication     all             ::1/128                 scram-sha-256
host all all 127.0.0.1/32 md5
host all all ::1/128 md5
"""


class TestWithoutTrust:
    def test_old_standalone_file(self) -> None:
        assert without_trust(INITDB_DEFAULT) == INITDB_DEFAULT_WITHOUT_TRUST

    @pytest.mark.parametrize("connection_type", ["host", "hostssl", "hostnossl", "hostgssenc", "hostnogssenc"])
    def test_every_host_type(self, connection_type: str) -> None:
        assert without_trust(f"{connection_type} all all 10.0.0.0/8 trust\n") == (
            f"{connection_type} all all 10.0.0.0/8 scram-sha-256\n"
        )

    def test_address_with_separate_netmask(self) -> None:
        assert without_trust("host all all 127.0.0.1 255.255.255.255 trust\n") == (
            "host all all 127.0.0.1 255.255.255.255 scram-sha-256\n"
        )

    def test_trailing_comment_is_kept(self) -> None:
        assert without_trust("local all all trust # keep me\n") == "local all all peer # keep me\n"

    def test_tabs_are_kept(self) -> None:
        assert without_trust("local\tall\tall\ttrust\n") == "local\tall\tall\tpeer\n"

    def test_last_line_without_newline(self) -> None:
        assert without_trust("local all all trust") == "local all all peer"

    def test_role_or_database_named_trust_is_kept(self) -> None:
        text = "local trust trust md5\nhost trust trust 127.0.0.1/32 md5\n"
        assert without_trust(text) == text

    def test_other_lines_are_kept(self) -> None:
        text = (
            "# local all all trust\n"
            "#host all all 0.0.0.0/0 trust\n"
            "\n"
            "   \n"
            "host all all 0.0.0.0/0 scram-sha-256\n"
            "local all postgres peer\n"
            "host all all 10.0.0.0/8 reject\n"
            "include_if_exists extra.conf\n"
        )
        assert without_trust(text) == text


class TestMain:
    def test_rewrites_the_file_in_place(self, tmp_path: Path) -> None:
        pg_hba = tmp_path / "pg_hba.conf"
        pg_hba.write_text(INITDB_DEFAULT)
        pg_hba.chmod(0o600)
        inode = pg_hba.stat().st_ino

        result = subprocess.run([sys.executable, "-I", str(SCRIPT), str(pg_hba)], capture_output=True, text=True)

        assert result.returncode == 0
        assert result.stdout == "==> Replaced trust authentication in pg_hba.conf\n"
        assert pg_hba.read_text() == INITDB_DEFAULT_WITHOUT_TRUST
        assert pg_hba.stat().st_ino == inode
        assert pg_hba.stat().st_mode & 0o777 == 0o600

    def test_shorter_result_leaves_no_old_bytes_behind(self, tmp_path: Path) -> None:
        pg_hba = tmp_path / "pg_hba.conf"
        pg_hba.write_text("local all all trust\nlocal replication all trust\n")

        subprocess.run([sys.executable, "-I", str(SCRIPT), str(pg_hba)], check=True, capture_output=True)

        assert pg_hba.read_text() == "local all all peer\nlocal replication all peer\n"

    def test_leaves_a_file_without_trust_untouched(self, tmp_path: Path) -> None:
        pg_hba = tmp_path / "pg_hba.conf"
        pg_hba.write_text(INITDB_DEFAULT_WITHOUT_TRUST)
        os.utime(pg_hba, (0, 0))

        result = subprocess.run([sys.executable, "-I", str(SCRIPT), str(pg_hba)], capture_output=True, text=True)

        assert result.returncode == 0
        assert result.stdout == ""
        assert pg_hba.read_text() == INITDB_DEFAULT_WITHOUT_TRUST
        assert pg_hba.stat().st_mtime == 0

    def test_missing_file_fails(self, tmp_path: Path) -> None:
        result = subprocess.run(
            [sys.executable, "-I", str(SCRIPT), str(tmp_path / "missing.conf")], capture_output=True, text=True
        )
        assert result.returncode != 0

    def test_usage_without_argument(self) -> None:
        result = subprocess.run([sys.executable, "-I", str(SCRIPT)], capture_output=True, text=True)
        assert result.returncode == 1
        assert "usage:" in result.stderr
