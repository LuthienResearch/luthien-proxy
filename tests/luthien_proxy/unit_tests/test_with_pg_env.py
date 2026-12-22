"""Tests for docker/with_pg_env.py."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "docker" / "with_pg_env.py"

_spec = importlib.util.spec_from_file_location("with_pg_env", SCRIPT)
assert _spec and _spec.loader
with_pg_env = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(with_pg_env)

pg_env_from_database_url = with_pg_env.pg_env_from_database_url
DatabaseUrlError = with_pg_env.DatabaseUrlError


def parse(url: str, default_port: str = "5432") -> dict[str, str]:
    return pg_env_from_database_url(url, default_port)


class TestCommonUrls:
    def test_full_url(self) -> None:
        assert parse("postgresql://luthien:secret@db:5433/luthien_control") == {
            "PGHOST": "db",
            "PGPORT": "5433",
            "PGUSER": "luthien",
            "PGPASSWORD": "secret",
            "PGDATABASE": "luthien_control",
        }

    def test_postgres_scheme(self) -> None:
        assert parse("postgres://u:p@db/x")["PGHOST"] == "db"

    def test_port_defaults_to_given_default(self) -> None:
        assert parse("postgresql://u:p@db/x", default_port="6000")["PGPORT"] == "6000"

    def test_password_with_colon_keeps_everything_after_the_first_colon(self) -> None:
        assert parse("postgresql://u:a:b@db/x")["PGPASSWORD"] == "a:b"


class TestPercentDecoding:
    def test_password_is_decoded(self) -> None:
        assert parse("postgresql://u:p%40ss@db/x")["PGPASSWORD"] == "p@ss"

    def test_shell_and_sql_characters_are_passed_through_literally(self) -> None:
        env = parse("postgresql://u:%24HOME%27%22%60id%60%3B@db/x")
        assert env["PGPASSWORD"] == "$HOME'\"`id`;"

    def test_user_and_database_are_decoded(self) -> None:
        env = parse("postgresql://my%20user:p@db/my%2Fdb")
        assert env["PGUSER"] == "my user"
        assert env["PGDATABASE"] == "my/db"

    def test_unix_socket_host_is_decoded(self) -> None:
        env = parse("postgresql://u:p@%2Fvar%2Frun%2Fpostgresql/x")
        assert env["PGHOST"] == "/var/run/postgresql"

    def test_plus_in_password_stays_a_plus(self) -> None:
        assert parse("postgresql://u:a+b@db/x")["PGPASSWORD"] == "a+b"


class TestHosts:
    def test_ipv6_host_with_port(self) -> None:
        env = parse("postgresql://u:p@[2001:db8::1]:5433/x")
        assert env["PGHOST"] == "2001:db8::1"
        assert env["PGPORT"] == "5433"

    def test_ipv6_host_without_port(self) -> None:
        env = parse("postgresql://u:p@[::1]/x")
        assert env["PGHOST"] == "::1"
        assert env["PGPORT"] == "5432"

    def test_host_list(self) -> None:
        env = parse("postgresql://u:p@a:1,b,c:3/x")
        assert env["PGHOST"] == "a,b,c"
        assert env["PGPORT"] == "1,5432,3"

    def test_query_host_is_used_when_the_url_has_none(self) -> None:
        env = parse("postgresql:///x?host=/tmp/socket&port=5434")
        assert env["PGHOST"] == "/tmp/socket"
        assert env["PGPORT"] == "5434"

    def test_query_host_is_ignored_when_the_url_has_one(self) -> None:
        env = parse("postgresql://u:p@db/x?host=other&port=1")
        assert env["PGHOST"] == "db"
        assert env["PGPORT"] == "5432"

    def test_no_host_leaves_host_and_port_unset(self) -> None:
        env = parse("postgresql:///x")
        assert "PGHOST" not in env
        assert "PGPORT" not in env

    def test_non_numeric_port_is_rejected(self) -> None:
        with pytest.raises(DatabaseUrlError, match="port"):
            parse("postgresql://u:p@db:abc/x")

    def test_unclosed_ipv6_bracket_is_rejected(self) -> None:
        with pytest.raises(DatabaseUrlError):
            parse("postgresql://u:p@[::1/x")

    def test_port_count_must_match_host_count(self) -> None:
        with pytest.raises(DatabaseUrlError, match="number of ports"):
            parse("postgresql:///x?host=a,b&port=1")

    def test_empty_host_in_list_is_rejected(self) -> None:
        with pytest.raises(DatabaseUrlError, match="empty host"):
            parse("postgresql://u:p@a,,b/x")


class TestQueryParameters:
    def test_tls_parameters_are_forwarded(self) -> None:
        env = parse(
            "postgresql://u:p@db/x?sslmode=verify-full&sslrootcert=/certs/ca.pem&sslcert=/certs/c.pem"
            "&sslkey=/certs/k.pem&sslcrl=/certs/crl.pem&ssl_min_protocol_version=TLSv1.3"
            "&ssl_max_protocol_version=TLSv1.3"
        )
        assert env["PGSSLMODE"] == "verify-full"
        assert env["PGSSLROOTCERT"] == "/certs/ca.pem"
        assert env["PGSSLCERT"] == "/certs/c.pem"
        assert env["PGSSLKEY"] == "/certs/k.pem"
        assert env["PGSSLCRL"] == "/certs/crl.pem"
        assert env["PGSSLMINPROTOCOLVERSION"] == "TLSv1.3"
        assert env["PGSSLMAXPROTOCOLVERSION"] == "TLSv1.3"

    def test_query_does_not_leak_into_the_database_name(self) -> None:
        assert parse("postgresql://u:p@db/x?sslmode=require")["PGDATABASE"] == "x"

    def test_last_repeated_value_wins(self) -> None:
        assert parse("postgresql://u:p@db/x?sslmode=disable&sslmode=verify-full")["PGSSLMODE"] == "verify-full"

    def test_unknown_parameters_are_ignored(self) -> None:
        env = parse("postgresql://u:p@db/x?application_name=gw")
        assert not any(name.startswith("PGSSL") for name in env)
        assert "PGAPPNAME" not in env

    def test_credentials_from_query_when_the_url_has_none(self) -> None:
        env = parse("postgresql://db/?user=q&password=a%26b&dbname=y")
        assert env["PGUSER"] == "q"
        assert env["PGPASSWORD"] == "a&b"
        assert "PGDATABASE" not in env

    def test_url_credentials_win_over_query(self) -> None:
        env = parse("postgresql://u:p@db/x?user=q&password=r&dbname=y")
        assert (env["PGUSER"], env["PGPASSWORD"], env["PGDATABASE"]) == ("u", "p", "x")

    def test_dbname_from_query_when_the_url_has_no_path(self) -> None:
        assert parse("postgresql://u:p@db?dbname=y&database=z")["PGDATABASE"] == "y"

    def test_malformed_query_is_rejected_without_echoing_it(self) -> None:
        with pytest.raises(DatabaseUrlError) as error:
            parse("postgresql://u:p@db/x?password_is_secret123")
        assert "secret123" not in str(error.value)


class TestRejectedUrls:
    @pytest.mark.parametrize("url", ["mysql://u:p@db/x", "db:5432/x", ""])
    def test_other_schemes_are_rejected(self, url: str) -> None:
        with pytest.raises(DatabaseUrlError, match="scheme"):
            parse(url)

    def test_nul_in_a_value_is_rejected(self) -> None:
        with pytest.raises(DatabaseUrlError, match="NUL"):
            parse("postgresql://u:p%00x@db/x")

    def test_missing_parts_are_left_unset(self) -> None:
        assert parse("postgresql://db") == {"PGHOST": "db", "PGPORT": "5432"}


def run_script(database_url: str, *command: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    env["DATABASE_URL"] = database_url
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *command],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )


class TestMain:
    def test_runs_the_command_with_the_pg_variables(self) -> None:
        result = run_script(
            "postgresql://u:p%40ss@[::1]:5433/x?sslmode=verify-full",
            sys.executable,
            "-c",
            "import os; print(os.environ['PGPASSWORD'], os.environ['PGHOST'], os.environ['PGSSLMODE'])",
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "p@ss ::1 verify-full"

    def test_bad_url_exits_without_printing_it(self) -> None:
        result = run_script("postgresql://u:hunter2@db:port/x", "true")
        assert result.returncode == 1
        assert "port is not a number" in result.stderr
        assert "hunter2" not in result.stderr + result.stdout

    def test_missing_command_exits_with_usage(self) -> None:
        result = run_script("postgresql://u:p@db/x")
        assert result.returncode == 1
        assert "usage" in result.stderr
