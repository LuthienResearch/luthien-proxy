"""Config management for ~/.luthien/config.toml."""

from __future__ import annotations

import os
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

import click
import tomli_w
from rich.console import Console
from rich.markup import escape

DEFAULT_CONFIG_DIR = Path.home() / ".luthien"
DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_DIR / "config.toml"

SECRET_KEYS = {"api_key", "admin_key"}


@dataclass
class LuthienConfig:
    gateway_url: str = "http://localhost:8000"
    api_key: str | None = None
    admin_key: str | None = None
    repo_path: str | None = None
    mode: str = "local"


class ConfigError(click.ClickException):
    """config.toml can't be used. The message names the file and the problem, never its contents."""


def _read_toml(path: Path) -> dict:
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{path} is not valid TOML: {error}") from None
    except UnicodeDecodeError:
        raise ConfigError(f"{path} is not UTF-8 text") from None
    except OSError as error:
        raise ConfigError(f"Can't read {path}: {error.strerror}") from None


def _table(data: dict, name: str, path: Path) -> dict:
    table = data.get(name, {})
    if not isinstance(table, dict):
        raise ConfigError(f"{path}: [{name}] must be a table")
    return table


def _optional_string(table: dict, section: str, key: str, path: Path) -> str | None:
    value = table.get(key)
    if value is not None and not isinstance(value, str):
        raise ConfigError(f"{path}: {key} in [{section}] must be a string")
    return value


def _string(table: dict, section: str, key: str, path: Path, default: str) -> str:
    value = _optional_string(table, section, key, path)
    return default if value is None else value


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> LuthienConfig:
    """Load config from TOML file. Returns defaults if file doesn't exist; raises ConfigError if it's unusable."""
    if not path.exists():
        return LuthienConfig()

    data = _read_toml(path)
    gateway = _table(data, "gateway", path)
    local = _table(data, "local", path)

    return LuthienConfig(
        gateway_url=_string(gateway, "gateway", "url", path, "http://localhost:8000"),
        api_key=_optional_string(gateway, "gateway", "api_key", path),
        admin_key=_optional_string(gateway, "gateway", "admin_key", path),
        repo_path=_optional_string(local, "local", "repo_path", path),
        mode=_string(local, "local", "mode", path, "local"),
    )


def _back_up_broken_config(path: Path) -> Path:
    backup = path.with_name(f"{path.name}.broken-{time.strftime('%Y%m%d-%H%M%S')}")
    try:
        os.link(path, backup, follow_symlinks=False)
        path.unlink()
    except OSError as error:
        raise ConfigError(f"Can't move {path} to {backup}: {error.strerror}") from None
    return backup


def load_config_or_start_fresh(console: Console, yes: bool, path: Path = DEFAULT_CONFIG_PATH) -> LuthienConfig:
    """Load the config; if it's unusable, move it aside (after asking, unless yes) and return defaults."""
    try:
        return load_config(path)
    except ConfigError as error:
        console.print(f"[yellow]{escape(error.message)}[/yellow]", soft_wrap=True)
    if not yes and not click.confirm("Move it aside and start with a fresh config?", default=False):
        raise SystemExit(1)
    backup = _back_up_broken_config(path)
    console.print(f"[dim]Moved the old config to {escape(str(backup))}[/dim]", soft_wrap=True)
    return LuthienConfig()


def save_config(config: LuthienConfig, path: Path = DEFAULT_CONFIG_PATH) -> None:
    """Save config to TOML file. Creates parent directories if needed."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    data: dict = {
        "gateway": {
            "url": config.gateway_url,
        },
        "local": {},
    }
    if config.api_key:
        data["gateway"]["api_key"] = config.api_key
    if config.admin_key:
        data["gateway"]["admin_key"] = config.admin_key
    if config.repo_path:
        data["local"]["repo_path"] = config.repo_path
    if config.mode:
        data["local"]["mode"] = config.mode

    with open(path, "wb") as f:
        tomli_w.dump(data, f)
    os.chmod(path, 0o600)
