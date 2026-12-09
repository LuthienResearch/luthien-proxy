"""Tests for Docker local build fallback when GHCR pull fails."""

from __future__ import annotations

import subprocess
from unittest.mock import MagicMock, patch

import pytest

from luthien_cli.commands.onboard import _head_commit, _onboard_docker
from luthien_cli.repo import ensure_repo_clone

CLONE_COMMIT = "0123456789abcdef0123456789abcdef01234567"


class TestLocalBuildFallback:
    """Test that docker compose pull failure offers local build fallback."""

    def _make_config(self, tmp_path):
        config = MagicMock()
        config.repo_path = str(tmp_path)
        (tmp_path / ".env.example").write_text("CLIENT_API_KEY=placeholder\n")
        return config

    @patch("luthien_cli.commands.onboard._show_results")
    @patch("luthien_cli.commands.onboard.save_config")
    @patch("luthien_cli.commands.onboard.wait_for_healthy", return_value=True)
    @patch("luthien_cli.commands.onboard.find_docker_ports", return_value={})
    @patch("luthien_cli.commands.onboard.ensure_repo_clone")
    @patch("luthien_cli.commands.onboard.click.confirm", return_value=True)
    @patch("luthien_cli.commands.onboard.subprocess.run")
    def test_pull_fail_offers_local_build(
        self,
        mock_run,
        mock_confirm,
        mock_clone,
        mock_ports,
        mock_healthy,
        mock_save,
        mock_show,
        tmp_path,
    ):
        """When pull fails and user accepts, clone repo and build locally."""
        config = self._make_config(tmp_path)
        console = MagicMock()

        clone_dir = tmp_path / "clone"
        clone_dir.mkdir()
        (clone_dir / ".env.example").write_text("")
        mock_clone.return_value = str(clone_dir)

        # First call: pull fails. Subsequent calls: build succeeds, down succeeds, up succeeds.
        mock_run.side_effect = [
            # docker compose pull — fails
            subprocess.CompletedProcess(
                args=["docker", "compose", "pull"],
                returncode=1,
                stdout="",
                stderr="403 Forbidden",
            ),
            subprocess.CompletedProcess(
                args=["git", "rev-parse", "HEAD"],
                returncode=0,
                stdout=f"{CLONE_COMMIT}\n",
                stderr="",
            ),
            # docker compose build — succeeds
            subprocess.CompletedProcess(
                args=["docker", "compose", "build"],
                returncode=0,
                stdout="",
                stderr="",
            ),
            # docker compose down — succeeds
            subprocess.CompletedProcess(
                args=["docker", "compose", "down"],
                returncode=0,
                stdout="",
                stderr="",
            ),
            subprocess.CompletedProcess(
                args=["docker", "compose", "up", "-d", "--wait", "db"],
                returncode=0,
                stdout="",
                stderr="",
            ),
            subprocess.CompletedProcess(
                args=["docker", "compose", "exec", "-T", "db", "psql"],
                returncode=0,
                stdout="",
                stderr="",
            ),
            # docker compose up — succeeds
            subprocess.CompletedProcess(
                args=["docker", "compose", "up"],
                returncode=0,
                stdout="",
                stderr="",
            ),
        ]

        _onboard_docker(console, config, "admin-test")

        # Verify clone was called
        mock_clone.assert_called_once()
        # repo_path stays on the managed artifact dir (not the clone)
        assert config.repo_path == str(tmp_path)
        # Verify build was run against the clone dir
        commit_call = mock_run.call_args_list[1]
        assert commit_call[0][0] == ["git", "--git-dir", str(clone_dir / ".git"), "rev-parse", "HEAD"]
        build_call = mock_run.call_args_list[2]
        assert build_call[0][0] == ["docker", "compose", "build"]
        assert build_call[1]["cwd"] == str(clone_dir)
        assert build_call[1]["env"]["BUILD_COMMIT"] == CLONE_COMMIT

    @patch("luthien_cli.commands.onboard.click.confirm", return_value=False)
    @patch("luthien_cli.commands.onboard.subprocess.run")
    def test_pull_fail_user_declines_suggests_local_mode(
        self,
        mock_run,
        mock_confirm,
        tmp_path,
    ):
        """When pull fails and user declines build, suggest local mode."""
        config = self._make_config(tmp_path)
        console = MagicMock()

        mock_run.return_value = subprocess.CompletedProcess(
            args=["docker", "compose", "pull"],
            returncode=1,
            stdout="",
            stderr="403 Forbidden",
        )

        with pytest.raises(SystemExit):
            _onboard_docker(console, config, "admin-test")

        printed = " ".join(str(call) for call in console.print.call_args_list)
        assert "luthien onboard" in printed

    @patch("luthien_cli.commands.onboard.ensure_repo_clone")
    @patch("luthien_cli.commands.onboard.click.confirm", return_value=True)
    @patch("luthien_cli.commands.onboard.subprocess.run")
    def test_build_fails_suggests_local_mode(
        self,
        mock_run,
        mock_confirm,
        mock_clone,
        tmp_path,
    ):
        """When local build also fails, suggest local mode."""
        config = self._make_config(tmp_path)
        console = MagicMock()

        clone_dir = tmp_path / "clone"
        clone_dir.mkdir()
        (clone_dir / ".env.example").write_text("")
        mock_clone.return_value = str(clone_dir)

        mock_run.side_effect = [
            # docker compose pull — fails
            subprocess.CompletedProcess(
                args=["docker", "compose", "pull"],
                returncode=1,
                stdout="",
                stderr="403 Forbidden",
            ),
            subprocess.CompletedProcess(
                args=["git", "rev-parse", "HEAD"],
                returncode=0,
                stdout=f"{CLONE_COMMIT}\n",
                stderr="",
            ),
            # docker compose build — also fails
            subprocess.CompletedProcess(
                args=["docker", "compose", "build"],
                returncode=1,
                stdout="",
                stderr="build error: some failure",
            ),
        ]

        with pytest.raises(SystemExit):
            _onboard_docker(console, config, "admin-test")

        printed = " ".join(str(call) for call in console.print.call_args_list)
        assert "luthien onboard" in printed
        assert "build failed" in printed.lower()

    @patch("luthien_cli.commands.onboard._show_results")
    @patch("luthien_cli.commands.onboard.save_config")
    @patch("luthien_cli.commands.onboard.wait_for_healthy", return_value=True)
    @patch("luthien_cli.commands.onboard.find_docker_ports", return_value={})
    @patch("luthien_cli.commands.onboard.subprocess.run")
    def test_pull_succeeds_no_fallback_offered(
        self,
        mock_run,
        mock_ports,
        mock_healthy,
        mock_save,
        mock_show,
        tmp_path,
    ):
        """When pull succeeds, no fallback prompt is shown."""
        config = self._make_config(tmp_path)
        console = MagicMock()

        # All commands succeed
        mock_run.return_value = subprocess.CompletedProcess(
            args=["docker", "compose", "pull"],
            returncode=0,
            stdout="",
            stderr="",
        )

        _onboard_docker(console, config, "admin-test")

        printed = " ".join(str(call) for call in console.print.call_args_list)
        assert "Could not pull" not in printed


def _make_repo_with_commit(path) -> str:
    git = ["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", f"init {path.name}"], check=True)
    return subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()


class TestHeadCommit:
    """Test the commit lookup that labels locally built images."""

    def test_returns_full_sha_of_checked_out_commit(self, tmp_path):
        expected = _make_repo_with_commit(tmp_path)

        assert _head_commit(str(tmp_path)) == expected
        assert len(expected) == 40

    def test_not_a_git_repo_returns_unknown(self, tmp_path):
        assert _head_commit(str(tmp_path)) == "unknown"

    def test_missing_directory_returns_unknown(self, tmp_path):
        assert _head_commit(str(tmp_path / "missing")) == "unknown"

    def test_ignores_repository_in_parent_directory(self, tmp_path):
        _make_repo_with_commit(tmp_path)
        clone_without_git = tmp_path / "clone"
        clone_without_git.mkdir()

        assert _head_commit(str(clone_without_git)) == "unknown"

    def test_ignores_broken_git_dir_inside_parent_repository(self, tmp_path):
        _make_repo_with_commit(tmp_path)
        clone_with_broken_git = tmp_path / "clone"
        (clone_with_broken_git / ".git").mkdir(parents=True)

        assert _head_commit(str(clone_with_broken_git)) == "unknown"

    def test_ignores_inherited_git_dir(self, tmp_path, monkeypatch):
        other_repo = tmp_path / "other"
        _make_repo_with_commit(other_repo)
        clone = tmp_path / "clone"
        expected = _make_repo_with_commit(clone)
        monkeypatch.setenv("GIT_DIR", str(other_repo / ".git"))

        assert _head_commit(str(clone)) == expected


class TestEnsureRepoClone:
    """Test the repo clone helper."""

    @patch("luthien_cli.repo.subprocess.run")
    @patch("luthien_cli.repo.shutil.which", return_value="/usr/bin/git")
    @patch("luthien_cli.repo.CLONE_DIR")
    def test_clones_fresh_repo(self, mock_clone_dir, mock_which, mock_run, tmp_path):
        """First call clones the repo with --depth 1."""
        dest = tmp_path / "clone"
        mock_clone_dir.__truediv__ = lambda self, x: dest / x
        # Make Path-like attributes work
        type(mock_clone_dir).is_dir = lambda self: False  # no .git dir
        mock_clone_dir.configure_mock(**{"__str__": lambda self: str(dest)})

        # Use a real Path for CLONE_DIR
        with patch("luthien_cli.repo.CLONE_DIR", dest):
            mock_run.return_value = subprocess.CompletedProcess(
                args=["git", "clone"],
                returncode=0,
                stdout="",
                stderr="",
            )

            result = ensure_repo_clone()

        assert result == str(dest)
        clone_call = mock_run.call_args[0][0]
        assert "clone" in clone_call
        assert "--depth" in clone_call

    @patch("luthien_cli.repo.subprocess.run")
    @patch("luthien_cli.repo.shutil.which", return_value="/usr/bin/git")
    def test_updates_existing_repo_with_fetch_reset(self, mock_which, mock_run, tmp_path):
        """When .git dir exists, uses fetch+reset instead of cloning."""
        dest = tmp_path / "clone"
        dest.mkdir()
        (dest / ".git").mkdir()

        with patch("luthien_cli.repo.CLONE_DIR", dest):
            mock_run.return_value = subprocess.CompletedProcess(
                args=["git", "fetch"],
                returncode=0,
                stdout="",
                stderr="",
            )

            result = ensure_repo_clone()

        assert result == str(dest)
        # Should have called fetch then reset (two subprocess.run calls)
        assert mock_run.call_count == 2
        fetch_call = mock_run.call_args_list[0][0][0]
        reset_call = mock_run.call_args_list[1][0][0]
        assert "fetch" in fetch_call
        assert "--depth" in fetch_call
        assert "reset" in reset_call
        assert "--hard" in reset_call

    @patch("luthien_cli.repo.shutil.which", return_value=None)
    def test_no_git_exits(self, mock_which):
        """When git is not found, exits with error."""
        with pytest.raises(SystemExit):
            ensure_repo_clone()

    @patch("luthien_cli.repo.subprocess.run")
    @patch("luthien_cli.repo.shutil.which", return_value="/usr/bin/git")
    def test_clone_failure_exits(self, mock_which, mock_run, tmp_path):
        """When git clone fails, exits with error."""
        dest = tmp_path / "clone"

        with patch("luthien_cli.repo.CLONE_DIR", dest):
            mock_run.return_value = subprocess.CompletedProcess(
                args=["git", "clone"],
                returncode=1,
                stdout="",
                stderr="fatal: could not access remote",
            )

            with pytest.raises(SystemExit):
                ensure_repo_clone()

    @patch("luthien_cli.repo.subprocess.run")
    @patch("luthien_cli.repo.shutil.which", return_value="/usr/bin/git")
    def test_fetch_failure_continues(self, mock_which, mock_run, tmp_path):
        """When git fetch fails on existing clone, warns but continues."""
        dest = tmp_path / "clone"
        dest.mkdir()
        (dest / ".git").mkdir()

        with patch("luthien_cli.repo.CLONE_DIR", dest):
            mock_run.return_value = subprocess.CompletedProcess(
                args=["git", "fetch"],
                returncode=1,
                stdout="",
                stderr="network error",
            )

            # Should not raise — uses existing files
            result = ensure_repo_clone()
            assert result == str(dest)
