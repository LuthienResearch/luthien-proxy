"""Tests for docker/start-gateway.sh port selection."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "docker" / "start-gateway.sh"


def gateway_port_seen_by_app(tmp_path: Path, env: dict[str, str]) -> str:
    fake_uv = tmp_path / "uv"
    fake_uv.write_text('#!/bin/sh\nprintf "%s" "$GATEWAY_PORT"\n')
    fake_uv.chmod(0o755)
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", **env},
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    return result.stdout


@pytest.mark.parametrize(
    ("env", "expected_port"),
    [
        ({}, "8000"),
        ({"GATEWAY_PORT": "", "PORT": ""}, "8000"),
        ({"PORT": "3000"}, "3000"),
        ({"GATEWAY_PORT": "", "PORT": "3000"}, "3000"),
        ({"GATEWAY_PORT": "9000"}, "9000"),
        ({"GATEWAY_PORT": "9000", "PORT": "3000"}, "9000"),
    ],
)
def test_gateway_port(tmp_path: Path, env: dict[str, str], expected_port: str) -> None:
    assert gateway_port_seen_by_app(tmp_path, env) == expected_port
