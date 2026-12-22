"""Tests for onboard command."""

import os
import socket
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from luthien_cli.commands.onboard import (
    _ensure_docker_env,
    _set_database_password,
    _write_local_env,
    _write_policy,
)
from luthien_cli.local_process import find_docker_ports as _find_docker_ports
from luthien_cli.local_process import find_free_port as _find_free_port
from luthien_cli.local_process import is_port_free as _is_port_free
from luthien_cli.main import cli


def test_write_policy(tmp_path):
    _write_policy(str(tmp_path), "http://localhost:8000")
    policy_path = tmp_path / "config" / "policy_config.yaml"
    assert policy_path.exists()
    content = policy_path.read_text()
    assert "OnboardingPolicy" in content
    assert "http://localhost:8000" in content


def test_write_local_env(tmp_path):
    """Local env uses passthrough auth with admin key, no proxy key."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_local_env(str(repo), "admin-test-key")
    env_content = (repo / ".env").read_text()
    assert "CLIENT_API_KEY" not in env_content
    assert "ADMIN_API_KEY=admin-test-key" in env_content
    assert "AUTH_MODE=both" in env_content
    assert "POLICY_SOURCE=file" in env_content
    assert "sqlite:///" in env_content
    assert "REDIS_URL" not in env_content


def test_ensure_docker_env_creates_from_scratch(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _ensure_docker_env(str(repo), "admin-test-key")
    env_content = (repo / ".env").read_text()
    assert "CLIENT_API_KEY" not in env_content
    assert "ADMIN_API_KEY=admin-test-key" in env_content
    assert "AUTH_MODE=both" in env_content
    assert "POLICY_SOURCE=file" in env_content


def test_ensure_docker_env_updates_existing(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".env").write_text("ADMIN_API_KEY=old-admin\nSOME_OTHER=value\n")
    _ensure_docker_env(str(repo), "admin-new-key")
    env_content = (repo / ".env").read_text()
    assert "ADMIN_API_KEY=admin-new-key" in env_content
    assert "SOME_OTHER=value" in env_content
    assert "old-admin" not in env_content


def test_ensure_docker_env_uncomments_auth_mode(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".env").write_text("# AUTH_MODE=passthrough\n")
    _ensure_docker_env(str(repo), "admin-key")
    env_content = (repo / ".env").read_text()
    assert "AUTH_MODE=both" in env_content
    assert "# AUTH_MODE" not in env_content


def test_ensure_docker_env_comments_out_compose_project_name(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".env").write_text("COMPOSE_PROJECT_NAME=luthien-proxy\nOTHER=val\n")
    _ensure_docker_env(str(repo), "admin-key")
    env_content = (repo / ".env").read_text()
    assert "\nCOMPOSE_PROJECT_NAME=" not in env_content
    assert "# COMPOSE_PROJECT_NAME=luthien-proxy" in env_content
    assert "OTHER=val" in env_content


def test_ensure_docker_env_leaves_already_commented_compose_project_name(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".env").write_text("# COMPOSE_PROJECT_NAME=luthien-proxy\n")
    _ensure_docker_env(str(repo), "admin-key")
    env_content = (repo / ".env").read_text()
    assert env_content.count("COMPOSE_PROJECT_NAME") == 1


def test_ensure_docker_env_falls_back_to_example(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".env.example").write_text("# AUTH_MODE=both\n")
    _ensure_docker_env(str(repo), "admin-key")
    env_content = (repo / ".env").read_text()
    assert "AUTH_MODE=both" in env_content


def test_onboard_local_full_flow(tmp_path):
    """Test the default local onboard flow (no policy prompt — uses onboarding policy)."""
    runner = CliRunner()
    config_path = tmp_path / "config.toml"
    repo_path = tmp_path / "managed-repo"
    repo_path.mkdir()
    (repo_path / "config").mkdir()

    with (
        patch("luthien_cli.commands.onboard.DEFAULT_CONFIG_PATH", config_path),
        patch("luthien_cli.commands.onboard.ensure_gateway_venv", return_value=str(repo_path)),
        patch("luthien_cli.commands.onboard.stop_gateway"),
        patch("luthien_cli.commands.onboard.start_gateway", return_value=12345),
        patch("luthien_cli.commands.onboard.wait_for_healthy", return_value=True),
        patch("luthien_cli.commands.onboard.find_free_port", return_value=8000),
        patch("luthien_cli.commands.onboard.webbrowser.open"),
        patch("luthien_cli.commands.claude._exec_claude"),
    ):
        result = runner.invoke(cli, ["onboard"], input="y\nn\nq\n")

    assert result.exit_code == 0, result.output
    assert "Gateway is running" in result.output
    assert "luthien claude" in result.output

    # Verify config saved with local mode
    config_content = config_path.read_text()
    assert 'mode = "local"' in config_content

    # Verify onboarding policy was written
    policy = (repo_path / "config" / "policy_config.yaml").read_text()
    assert "OnboardingPolicy" in policy

    # Verify .env has sqlite and admin key, no proxy key
    env_content = (repo_path / ".env").read_text()
    assert "sqlite:///" in env_content
    assert "ADMIN_API_KEY=" in env_content
    assert "CLIENT_API_KEY" not in env_content


def _onboard_local_patches(config_path, repo_path):
    return (
        patch("luthien_cli.commands.onboard.DEFAULT_CONFIG_PATH", config_path),
        patch("luthien_cli.commands.onboard.ensure_gateway_venv", return_value=str(repo_path)),
        patch("luthien_cli.commands.onboard.stop_gateway"),
        patch("luthien_cli.commands.onboard.start_gateway", return_value=12345),
        patch("luthien_cli.commands.onboard.wait_for_healthy", return_value=True),
        patch("luthien_cli.commands.onboard.find_free_port", return_value=8000),
        patch("luthien_cli.commands.onboard.webbrowser.open"),
        patch("luthien_cli.commands.claude._exec_claude"),
    )


def test_onboard_yes_moves_a_broken_config_aside_and_continues(tmp_path):
    config_path = tmp_path / "config.toml"
    config_path.write_text('[gateway]\nadmin_key = "unterminated\n')
    repo_path = tmp_path / "managed-repo"
    (repo_path / "config").mkdir(parents=True)

    with ExitStack() as stack:
        for context in _onboard_local_patches(config_path, repo_path):
            stack.enter_context(context)
        result = CliRunner().invoke(cli, ["onboard", "-y"], input="n\nq\n")

    assert result.exit_code == 0, result.output
    assert "is not valid TOML" in " ".join(result.output.split())
    assert 'mode = "local"' in config_path.read_text()
    [backup] = tmp_path.glob("config.toml.broken-*")
    assert "unterminated" in backup.read_text()


def test_onboard_declining_to_move_a_broken_config_changes_nothing(tmp_path):
    config_path = tmp_path / "config.toml"
    broken = '[gateway]\nadmin_key = "unterminated\n'
    config_path.write_text(broken)
    repo_path = tmp_path / "managed-repo"
    (repo_path / "config").mkdir(parents=True)

    with ExitStack() as stack:
        for context in _onboard_local_patches(config_path, repo_path):
            stack.enter_context(context)
        start_gateway = stack.enter_context(patch("luthien_cli.commands.onboard.start_gateway"))
        result = CliRunner().invoke(cli, ["onboard"], input="y\nn\n")

    assert result.exit_code == 1
    assert config_path.read_text() == broken
    assert not list(tmp_path.glob("config.toml.broken-*"))
    start_gateway.assert_not_called()


def test_onboard_docker_full_flow(tmp_path):
    """Test the --docker onboard flow."""
    runner = CliRunner()
    config_path = tmp_path / "config.toml"
    repo_path = tmp_path / "managed-repo"
    repo_path.mkdir()
    (repo_path / "docker-compose.yaml").touch()
    (repo_path / ".env.example").write_text("# AUTH_MODE=both\n")

    with (
        patch("luthien_cli.commands.onboard.DEFAULT_CONFIG_PATH", config_path),
        patch("luthien_cli.commands.onboard.ensure_repo", return_value=str(repo_path)),
        patch("luthien_cli.commands.onboard.subprocess.run") as mock_run,
        patch("luthien_cli.commands.onboard.wait_for_healthy", return_value=True),
        patch("luthien_cli.commands.onboard.find_docker_ports", return_value={"GATEWAY_PORT": "9123"}),
        patch("luthien_cli.commands.onboard.webbrowser.open"),
        patch("luthien_cli.commands.claude._exec_claude"),
    ):
        mock_run.return_value = MagicMock(returncode=0)
        result = runner.invoke(cli, ["onboard", "--docker"], input="y\nn\nq\n")

    assert result.exit_code == 0, result.output
    assert "Gateway is running" in result.output
    assert "luthien claude" in result.output

    commands = [c.args[0] for c in mock_run.call_args_list]
    assert commands == [
        ["docker", "compose", "pull"],
        ["docker", "compose", "down", "--remove-orphans"],
        ["docker", "compose", "up", "-d", "--wait", "db"],
        _SET_PASSWORD_COMMAND,
        ["docker", "compose", "up", "-d"],
    ]

    # Verify port overrides were passed to docker compose up
    db_up_call, up_call = mock_run.call_args_list[2], mock_run.call_args_list[4]
    assert db_up_call.kwargs["env"]["GATEWAY_PORT"] == "9123"
    assert up_call.kwargs["env"]["GATEWAY_PORT"] == "9123"

    # Verify CLI config saves the actual gateway URL with the non-default port
    config_content = config_path.read_text()
    assert "9123" in config_content
    assert 'mode = "docker"' in config_content

    # Verify onboarding policy was written with correct gateway URL
    policy = (repo_path / "config" / "policy_config.yaml").read_text()
    assert "OnboardingPolicy" in policy
    assert "9123" in policy


def test_onboard_docker_failure(tmp_path):
    runner = CliRunner()
    config_path = tmp_path / "config.toml"
    repo_path = tmp_path / "managed-repo"
    repo_path.mkdir()
    (repo_path / "docker-compose.yaml").touch()
    (repo_path / ".env.example").write_text("CLIENT_API_KEY=placeholder\n")

    clone_dir = tmp_path / "clone"
    clone_dir.mkdir()
    (clone_dir / ".env.example").write_text("")

    with (
        patch("luthien_cli.commands.onboard.DEFAULT_CONFIG_PATH", config_path),
        patch("luthien_cli.commands.onboard.ensure_repo", return_value=str(repo_path)),
        patch("luthien_cli.commands.onboard.ensure_repo_clone", return_value=str(clone_dir)),
        patch("luthien_cli.commands.onboard.subprocess.run") as mock_run,
    ):
        # pull fails, then build also fails (--yes auto-accepts the fallback)
        mock_run.side_effect = [
            MagicMock(returncode=1, stderr="compose error"),  # pull
            MagicMock(returncode=0, stdout="0123456789abcdef0123456789abcdef01234567\n"),
            MagicMock(returncode=1, stdout="", stderr="build error"),  # build
        ]
        result = runner.invoke(cli, ["onboard", "--docker", "-y"])

    assert result.exit_code != 0
    assert "could not pull" in result.output.lower()
    assert "luthien onboard" in result.output


_SET_PASSWORD_COMMAND = [
    "docker",
    "compose",
    "exec",
    "-T",
    "db",
    "psql",
    "-q",
    "-v",
    "ON_ERROR_STOP=1",
    "-U",
    "luthien",
    "-d",
    "luthien_control",
]


def _run_docker_onboard(tmp_path, run_results):
    config_path = tmp_path / "config.toml"
    repo_path = tmp_path / "managed-repo"
    repo_path.mkdir()
    (repo_path / "docker-compose.yaml").touch()

    with (
        patch("luthien_cli.commands.onboard.DEFAULT_CONFIG_PATH", config_path),
        patch("luthien_cli.commands.onboard.ensure_repo", return_value=str(repo_path)),
        patch("luthien_cli.commands.onboard.subprocess.run", side_effect=run_results) as mock_run,
        patch("luthien_cli.commands.onboard.wait_for_healthy", return_value=True),
        patch("luthien_cli.commands.onboard.find_docker_ports", return_value={}),
        patch("luthien_cli.commands.onboard.webbrowser.open"),
    ):
        result = CliRunner().invoke(cli, ["onboard", "--docker", "-y"], input="q")

    return result, mock_run, repo_path


def test_ensure_docker_env_replaces_local_mode_policy_path(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_local_env(str(repo), "admin-key")
    _ensure_docker_env(str(repo), "admin-key")
    env_content = (repo / ".env").read_text()
    assert "\nPOLICY_CONFIG=/app/config/policy_config.yaml\n" in env_content
    assert str(repo) not in env_content.split("POLICY_CONFIG=", 1)[1].splitlines()[0]


def test_ensure_docker_env_returns_written_postgres_password(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    password = _ensure_docker_env(str(repo), "admin-key")
    assert f"\nPOSTGRES_PASSWORD={password}\n" in (repo / ".env").read_text()


_NO_STATEMENT_LOGGING = (
    "SET log_statement = 'none';\nSET log_min_duration_statement = -1;\nSET log_min_error_statement = panic;\n"
)


def test_onboard_docker_sets_database_password_from_env(tmp_path):
    ok = MagicMock(returncode=0, stderr="")
    result, mock_run, repo_path = _run_docker_onboard(tmp_path, [ok] * 5)

    assert result.exit_code == 0, result.output
    env_lines = (repo_path / ".env").read_text().splitlines()
    password = next(line.split("=", 1)[1] for line in env_lines if line.startswith("POSTGRES_PASSWORD="))
    set_password_call = mock_run.call_args_list[3]
    assert set_password_call.args[0] == _SET_PASSWORD_COMMAND
    assert set_password_call.kwargs["input"] == f"{_NO_STATEMENT_LOGGING}ALTER ROLE luthien PASSWORD '{password}';\n"
    assert all(password not in " ".join(c.args[0]) for c in mock_run.call_args_list)


def test_set_database_password_escapes_single_quotes(tmp_path):
    with patch("luthien_cli.commands.onboard.subprocess.run", return_value=MagicMock(returncode=0)) as mock_run:
        _set_database_password(MagicMock(), str(tmp_path), "it's")
    assert mock_run.call_args.kwargs["input"] == f"{_NO_STATEMENT_LOGGING}ALTER ROLE luthien PASSWORD 'it''s';\n"


def test_onboard_docker_stops_when_database_does_not_start(tmp_path):
    ok = MagicMock(returncode=0, stderr="")
    db_failed = MagicMock(returncode=1, stderr="container db is unhealthy")
    result, mock_run, _ = _run_docker_onboard(tmp_path, [ok, ok, db_failed])

    assert result.exit_code == 1
    assert "docker compose up db failed" in result.output
    assert "container db is unhealthy" in result.output
    assert mock_run.call_count == 3


def test_onboard_docker_stops_when_database_password_cannot_be_set(tmp_path):
    ok = MagicMock(returncode=0, stderr="")
    psql_failed = MagicMock(returncode=1, stderr='role "luthien" does not exist')
    with patch("luthien_cli.commands.onboard.time.sleep") as mock_sleep:
        result, mock_run, _ = _run_docker_onboard(tmp_path, [ok, ok, ok] + [psql_failed] * 5)

    assert result.exit_code == 1
    assert "Setting the database password failed" in result.output
    assert 'role "luthien" does not exist' in result.output
    assert mock_run.call_count == 8
    assert mock_sleep.call_count == 4


def test_onboard_docker_retries_database_password_while_postgres_restarts_after_init(tmp_path):
    ok = MagicMock(returncode=0, stderr="")
    socket_missing = MagicMock(
        returncode=2, stderr='connection to server on socket "/var/run/postgresql/.s.PGSQL.5432" failed'
    )
    with patch("luthien_cli.commands.onboard.time.sleep") as mock_sleep:
        result, mock_run, _ = _run_docker_onboard(tmp_path, [ok, ok, ok, socket_missing, socket_missing, ok, ok])

    assert result.exit_code == 0, result.output
    assert [c.args[0] for c in mock_run.call_args_list[3:6]] == [_SET_PASSWORD_COMMAND] * 3
    assert mock_run.call_args_list[6].args[0] == ["docker", "compose", "up", "-d"]
    assert [c.args for c in mock_sleep.call_args_list] == [(1,), (1,)]


def test_set_database_password_reports_last_error_after_all_attempts_fail(tmp_path):
    console = MagicMock()
    attempts = [MagicMock(returncode=2, stderr=f"attempt {n} failed") for n in range(1, 6)]
    with (
        patch("luthien_cli.commands.onboard.subprocess.run", side_effect=attempts) as mock_run,
        patch("luthien_cli.commands.onboard.time.sleep") as mock_sleep,
        pytest.raises(SystemExit) as exit_info,
    ):
        _set_database_password(console, str(tmp_path), "password")

    assert exit_info.value.code == 1
    assert mock_run.call_count == 5
    assert mock_sleep.call_count == 4
    assert "attempt 5 failed" in console.print.call_args.args[0]


def test_onboard_local_gateway_unhealthy(tmp_path):
    runner = CliRunner()
    config_path = tmp_path / "config.toml"
    repo_path = tmp_path / "managed-repo"
    repo_path.mkdir()
    (repo_path / "config").mkdir()

    with (
        patch("luthien_cli.commands.onboard.DEFAULT_CONFIG_PATH", config_path),
        patch("luthien_cli.commands.onboard.ensure_gateway_venv", return_value=str(repo_path)),
        patch("luthien_cli.commands.onboard.stop_gateway"),
        patch("luthien_cli.commands.onboard.start_gateway", return_value=12345),
        patch("luthien_cli.commands.onboard.wait_for_healthy", return_value=False),
        patch("luthien_cli.commands.onboard.find_free_port", return_value=8000),
    ):
        result = runner.invoke(cli, ["onboard", "-y"])

    assert result.exit_code != 0
    assert "healthy" in result.output.lower()


# === Port selection tests ===


def test_is_port_free_on_unbound_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        _, free_port = s.getsockname()
    assert _is_port_free(free_port) is True


def test_is_port_free_on_bound_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        _, bound_port = s.getsockname()
        s.listen(1)
        assert _is_port_free(bound_port) is False


def test_find_free_port_returns_start_when_available():
    with patch("luthien_cli.local_process.is_port_free", return_value=True):
        assert _find_free_port(5433) == 5433


def test_find_free_port_skips_occupied():
    with patch(
        "luthien_cli.local_process.is_port_free",
        side_effect=[False, False, True],
    ):
        assert _find_free_port(5433) == 5435


def test_find_free_port_raises_after_exhaustion():
    with patch("luthien_cli.local_process.is_port_free", return_value=False):
        with pytest.raises(RuntimeError, match="Could not find a free port"):
            _find_free_port(5433)


def test_find_free_port_skips_excluded():
    with patch("luthien_cli.local_process.is_port_free", return_value=True):
        assert _find_free_port(5433, exclude={5433, 5434}) == 5435


def test_find_docker_ports_respects_env_vars():
    with patch.dict("os.environ", {"GATEWAY_PORT": "9999"}):
        with patch("luthien_cli.local_process.find_free_port", return_value=5433):
            result = _find_docker_ports()
            assert "GATEWAY_PORT" not in result
            assert "POSTGRES_PORT" in result or "REDIS_PORT" in result


def test_find_docker_ports_auto_selects():
    clean_env = {k: v for k, v in os.environ.items() if k not in ("POSTGRES_PORT", "REDIS_PORT", "GATEWAY_PORT")}
    with patch.dict("os.environ", clean_env, clear=True):
        with patch("luthien_cli.local_process.find_free_port", side_effect=[5433, 6379, 8000]):
            result = _find_docker_ports()
            assert result == {"POSTGRES_PORT": "5433", "REDIS_PORT": "6379", "GATEWAY_PORT": "8000"}


def test_onboard_shows_config_locations(tmp_path):
    """Success panel shows where config files are stored."""
    runner = CliRunner()
    config_path = tmp_path / "config.toml"
    repo_path = tmp_path / "managed-repo"
    repo_path.mkdir()
    (repo_path / "config").mkdir()

    with (
        patch("luthien_cli.commands.onboard.DEFAULT_CONFIG_PATH", config_path),
        patch("luthien_cli.commands.onboard.ensure_gateway_venv", return_value=str(repo_path)),
        patch("luthien_cli.commands.onboard.stop_gateway"),
        patch("luthien_cli.commands.onboard.start_gateway", return_value=12345),
        patch("luthien_cli.commands.onboard.wait_for_healthy", return_value=True),
        patch("luthien_cli.commands.onboard.find_free_port", return_value=8000),
        patch("luthien_cli.commands.onboard.webbrowser.open"),
        patch("luthien_cli.commands.claude._exec_claude"),
    ):
        result = runner.invoke(cli, ["onboard"], input="y\nn\nq\n")

    assert result.exit_code == 0, result.output
    assert "config.toml" in result.output
    assert "luthien config" in result.output
    assert "luthien-proxy" in result.output


def test_onboard_shows_uninstall_instructions(tmp_path):
    runner = CliRunner()
    config_path = tmp_path / "config.toml"
    repo_path = tmp_path / "managed-repo"
    repo_path.mkdir()
    (repo_path / "config").mkdir()

    with (
        patch("luthien_cli.commands.onboard.DEFAULT_CONFIG_PATH", config_path),
        patch("luthien_cli.commands.onboard.ensure_gateway_venv", return_value=str(repo_path)),
        patch("luthien_cli.commands.onboard.stop_gateway"),
        patch("luthien_cli.commands.onboard.start_gateway", return_value=12345),
        patch("luthien_cli.commands.onboard.wait_for_healthy", return_value=True),
        patch("luthien_cli.commands.onboard.find_free_port", return_value=8000),
        patch("luthien_cli.commands.onboard.webbrowser.open"),
        patch("luthien_cli.commands.claude._exec_claude"),
    ):
        result = runner.invoke(cli, ["onboard"], input="y\nn\nq\n")

    assert result.exit_code == 0, result.output
    assert "uv tool uninstall" in result.output


def test_onboard_opens_browser(tmp_path):
    runner = CliRunner()
    config_path = tmp_path / "config.toml"
    repo_path = tmp_path / "managed-repo"
    repo_path.mkdir()
    (repo_path / "config").mkdir()

    with (
        patch("luthien_cli.commands.onboard.DEFAULT_CONFIG_PATH", config_path),
        patch("luthien_cli.commands.onboard.ensure_gateway_venv", return_value=str(repo_path)),
        patch("luthien_cli.commands.onboard.stop_gateway"),
        patch("luthien_cli.commands.onboard.start_gateway", return_value=12345),
        patch("luthien_cli.commands.onboard.wait_for_healthy", return_value=True),
        patch("luthien_cli.commands.onboard.find_free_port", return_value=8000),
        patch("luthien_cli.commands.onboard.webbrowser.open") as mock_browser,
        patch("luthien_cli.commands.claude._exec_claude"),
    ):
        result = runner.invoke(cli, ["onboard"], input="y\nn\nq\n")

    assert result.exit_code == 0, result.output
    mock_browser.assert_called_once_with("http://localhost:8000/policy-config")


def test_onboard_local_with_proxy_ref(tmp_path):
    """--proxy-ref is passed through to ensure_gateway_venv."""
    runner = CliRunner()
    config_path = tmp_path / "config.toml"
    repo_path = tmp_path / "managed-repo"
    repo_path.mkdir()
    (repo_path / "config").mkdir()

    with (
        patch("luthien_cli.commands.onboard.DEFAULT_CONFIG_PATH", config_path),
        patch("luthien_cli.commands.onboard.ensure_gateway_venv", return_value=str(repo_path)) as mock_venv,
        patch("luthien_cli.commands.onboard.stop_gateway"),
        patch("luthien_cli.commands.onboard.start_gateway", return_value=12345),
        patch("luthien_cli.commands.onboard.wait_for_healthy", return_value=True),
        patch("luthien_cli.commands.onboard.find_free_port", return_value=8000),
        patch("luthien_cli.commands.onboard.webbrowser.open"),
        patch("luthien_cli.commands.claude._exec_claude"),
    ):
        result = runner.invoke(cli, ["onboard", "--proxy-ref", "abc123"], input="y\nn\nq\n")

    assert result.exit_code == 0, result.output
    mock_venv.assert_called_once_with(proxy_ref="abc123", force_reinstall=True)


def test_onboard_docker_with_proxy_ref_errors(tmp_path):
    """--proxy-ref with --docker should error."""
    runner = CliRunner()
    config_path = tmp_path / "config.toml"

    with patch("luthien_cli.commands.onboard.DEFAULT_CONFIG_PATH", config_path):
        result = runner.invoke(cli, ["onboard", "--docker", "--proxy-ref", "abc123", "-y"])

    assert result.exit_code != 0
    assert "docker" in result.output.lower()


def test_onboard_local_with_pr_ref(tmp_path):
    """--proxy-ref '#123' resolves PR before passing to ensure_gateway_venv."""
    runner = CliRunner()
    config_path = tmp_path / "config.toml"
    repo_path = tmp_path / "managed-repo"
    repo_path.mkdir()
    (repo_path / "config").mkdir()

    with (
        patch("luthien_cli.commands.onboard.DEFAULT_CONFIG_PATH", config_path),
        patch("luthien_cli.commands.onboard.resolve_proxy_ref", return_value="feature/cool") as mock_resolve,
        patch("luthien_cli.commands.onboard.ensure_gateway_venv", return_value=str(repo_path)) as mock_venv,
        patch("luthien_cli.commands.onboard.stop_gateway"),
        patch("luthien_cli.commands.onboard.start_gateway", return_value=12345),
        patch("luthien_cli.commands.onboard.wait_for_healthy", return_value=True),
        patch("luthien_cli.commands.onboard.find_free_port", return_value=8000),
        patch("luthien_cli.commands.onboard.webbrowser.open"),
        patch("luthien_cli.commands.claude._exec_claude"),
    ):
        result = runner.invoke(cli, ["onboard", "--proxy-ref", "#123"], input="y\nn\nq\n")

    assert result.exit_code == 0, result.output
    mock_resolve.assert_called_once_with("#123")
    mock_venv.assert_called_once_with(proxy_ref="feature/cool", force_reinstall=True)


def test_onboard_local_stops_gateway_before_finding_port(tmp_path):
    """Regression: stop_gateway must be called before find_free_port in _onboard_local.

    Bug 5: If stop_gateway is called after find_free_port, the old gateway's port
    won't be freed in time for the port selection to reclaim it, causing port conflicts.
    """
    runner = CliRunner()
    config_path = tmp_path / "config.toml"
    repo_path = tmp_path / "managed-repo"
    repo_path.mkdir()
    (repo_path / "config").mkdir()

    call_order = []

    def track_stop_gateway(*args, **kwargs):
        call_order.append("stop_gateway")

    def track_find_free_port(*args, **kwargs):
        call_order.append("find_free_port")
        return 8000

    with (
        patch("luthien_cli.commands.onboard.DEFAULT_CONFIG_PATH", config_path),
        patch("luthien_cli.commands.onboard.ensure_gateway_venv", return_value=str(repo_path)),
        patch("luthien_cli.commands.onboard.stop_gateway", side_effect=track_stop_gateway),
        patch("luthien_cli.commands.onboard.start_gateway", return_value=12345),
        patch("luthien_cli.commands.onboard.wait_for_healthy", return_value=True),
        patch("luthien_cli.commands.onboard.find_free_port", side_effect=track_find_free_port),
        patch("luthien_cli.commands.onboard.webbrowser.open"),
        patch("luthien_cli.commands.claude._exec_claude"),
    ):
        result = runner.invoke(cli, ["onboard"], input="y\nn\nq\n")

    assert result.exit_code == 0, result.output
    assert call_order == ["stop_gateway", "find_free_port"], (
        f"stop_gateway must be called before find_free_port, got order: {call_order}"
    )
