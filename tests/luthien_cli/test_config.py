"""Tests for config module."""

import io
import os
import stat
import subprocess
import sys
from unittest.mock import patch

import pytest
from rich.console import Console

from luthien_cli.config import ConfigError, LuthienConfig, load_config, load_config_or_start_fresh, save_config


@pytest.fixture
def config_dir(tmp_path):
    """Use a temp dir for config instead of ~/.luthien/."""
    config_path = tmp_path / "config.toml"
    return tmp_path, config_path


def test_load_config_returns_defaults_when_no_file(config_dir):
    _, config_path = config_dir
    config = load_config(config_path)
    assert config.gateway_url == "http://localhost:8000"
    assert config.api_key is None
    assert config.admin_key is None
    assert config.repo_path is None


def test_save_and_load_roundtrip(config_dir):
    _, config_path = config_dir
    config = LuthienConfig(
        gateway_url="http://remote:9000",
        api_key="sk-test",
        admin_key="admin-test",
        repo_path="/home/user/luthien-proxy",
    )
    save_config(config, config_path)
    loaded = load_config(config_path)
    assert loaded.gateway_url == "http://remote:9000"
    assert loaded.api_key == "sk-test"
    assert loaded.admin_key == "admin-test"
    assert loaded.repo_path == "/home/user/luthien-proxy"


def test_save_creates_parent_directory(tmp_path):
    config_path = tmp_path / "subdir" / "config.toml"
    config = LuthienConfig()
    save_config(config, config_path)
    assert config_path.exists()


def test_load_config_ignores_unknown_keys(config_dir):
    _, config_path = config_dir
    config_path.write_text('[gateway]\nurl = "http://x"\nfoo = "bar"\n')
    config = load_config(config_path)
    assert config.gateway_url == "http://x"


BROKEN_TOML = '[gateway]\nadmin_key = "admin-secret-value\nurl = "http://x"\n'


class TestMalformedConfig:
    def test_invalid_toml_names_the_file_and_line_but_not_the_contents(self, config_dir):
        _, config_path = config_dir
        config_path.write_text(BROKEN_TOML)
        with pytest.raises(ConfigError) as error:
            load_config(config_path)
        assert str(config_path) in error.value.message
        assert "line 2" in error.value.message
        assert "admin-secret-value" not in error.value.message

    def test_non_utf8_file(self, config_dir):
        _, config_path = config_dir
        config_path.write_bytes(b'[gateway]\nurl = "\xff\xfe"\n')
        with pytest.raises(ConfigError, match="not UTF-8"):
            load_config(config_path)

    def test_directory_in_place_of_the_file(self, config_dir):
        _, config_path = config_dir
        config_path.mkdir()
        with pytest.raises(ConfigError, match="Can't read"):
            load_config(config_path)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root can read any file")
    def test_unreadable_file(self, config_dir):
        _, config_path = config_dir
        config_path.write_text('[gateway]\nurl = "http://x"\n')
        config_path.chmod(0)
        with pytest.raises(ConfigError, match="Permission denied"):
            load_config(config_path)

    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            ('gateway = "http://x"\n', r"\[gateway\] must be a table"),
            ("[local]\nmode = 3\n", r"mode in \[local\] must be a string"),
            ("[gateway]\nurl = 8000\n", r"url in \[gateway\] must be a string"),
            ("[local]\nrepo_path = ['/a']\n", r"repo_path in \[local\] must be a string"),
        ],
    )
    def test_wrong_value_types(self, config_dir, content, expected):
        _, config_path = config_dir
        config_path.write_text(content)
        with pytest.raises(ConfigError, match=expected):
            load_config(config_path)

    def test_wrong_type_secret_is_not_echoed(self, config_dir):
        _, config_path = config_dir
        config_path.write_text("[gateway]\nadmin_key = 123456789\n")
        with pytest.raises(ConfigError) as error:
            load_config(config_path)
        assert "123456789" not in error.value.message


def _console() -> Console:
    return Console(file=io.StringIO())


class TestLoadConfigOrStartFresh:
    def test_valid_config_is_loaded_and_left_in_place(self, config_dir):
        tmp_path, config_path = config_dir
        save_config(LuthienConfig(admin_key="admin-x"), config_path)
        config = load_config_or_start_fresh(_console(), yes=False, path=config_path)
        assert config.admin_key == "admin-x"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["config.toml"]

    def test_yes_moves_a_broken_config_aside_keeping_contents_and_mode(self, config_dir):
        tmp_path, config_path = config_dir
        config_path.write_text(BROKEN_TOML)
        config_path.chmod(0o600)

        config = load_config_or_start_fresh(_console(), yes=True, path=config_path)

        assert config == LuthienConfig()
        assert not config_path.exists()
        [backup] = tmp_path.glob("config.toml.broken-*")
        assert backup.read_text() == BROKEN_TOML
        assert stat.S_IMODE(backup.stat().st_mode) == 0o600

    def test_declining_leaves_the_file_untouched(self, config_dir):
        tmp_path, config_path = config_dir
        config_path.write_text(BROKEN_TOML)
        with patch("luthien_cli.config.click.confirm", return_value=False), pytest.raises(SystemExit) as exit_info:
            load_config_or_start_fresh(_console(), yes=False, path=config_path)
        assert exit_info.value.code == 1
        assert config_path.read_text() == BROKEN_TOML
        assert sorted(p.name for p in tmp_path.iterdir()) == ["config.toml"]

    def test_confirming_moves_it_aside(self, config_dir):
        tmp_path, config_path = config_dir
        config_path.write_text(BROKEN_TOML)
        with patch("luthien_cli.config.click.confirm", return_value=True):
            load_config_or_start_fresh(_console(), yes=False, path=config_path)
        assert not config_path.exists()
        assert len(list(tmp_path.glob("config.toml.broken-*"))) == 1

    def test_existing_backup_is_never_overwritten(self, config_dir):
        tmp_path, config_path = config_dir
        config_path.write_text(BROKEN_TOML)
        earlier_backup = tmp_path / "config.toml.broken-20260101-000000"
        earlier_backup.write_text("earlier")
        with (
            patch("luthien_cli.config.time.strftime", return_value="20260101-000000"),
            pytest.raises(ConfigError, match="Can't move"),
        ):
            load_config_or_start_fresh(_console(), yes=True, path=config_path)
        assert earlier_backup.read_text() == "earlier"
        assert config_path.read_text() == BROKEN_TOML

    def test_symlinked_config_moves_the_link_not_its_target(self, config_dir):
        tmp_path, config_path = config_dir
        target = tmp_path / "dotfiles-config.toml"
        target.write_text(BROKEN_TOML)
        config_path.symlink_to(target)

        load_config_or_start_fresh(_console(), yes=True, path=config_path)

        [backup] = tmp_path.glob("config.toml.broken-*")
        assert backup.is_symlink()
        assert target.read_text() == BROKEN_TOML
        assert not config_path.exists() and not config_path.is_symlink()


def _run_cli(home, *args):
    env = {**os.environ, "HOME": str(home)}
    return subprocess.run(
        [sys.executable, "-c", "from luthien_cli.main import cli; cli()", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize("args", [("status",), ("config", "show")])
def test_commands_report_a_broken_config_without_a_traceback(tmp_path, args):
    config_dir = tmp_path / ".luthien"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text(BROKEN_TOML)

    result = _run_cli(tmp_path, *args)

    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert "config.toml is not valid TOML" in result.stderr
    assert "admin-secret-value" not in result.stdout + result.stderr
