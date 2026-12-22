"""Tests for the HEALTHCHECK in the gateway and standalone Dockerfiles."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

DOCKER_DIR = Path(__file__).resolve().parents[3] / "docker"


def healthcheck_command(dockerfile: Path) -> str:
    instruction = dockerfile.read_text().split("\nHEALTHCHECK ", 1)[1]
    command_line = instruction.split("\\\n", 1)[1].split("\n", 1)[0]
    return command_line.strip().removeprefix("CMD ")


def url_probed_by_healthcheck(dockerfile: Path, tmp_path: Path, env: dict[str, str]) -> str:
    fakes = {"curl": 'printf "%s" "$2"', "redis-cli": "true", "pg_isready": "true"}
    for name, body in fakes.items():
        fake = tmp_path / name
        fake.write_text(f"#!/bin/sh\n{body}\n")
        fake.chmod(0o755)
    result = subprocess.run(
        ["sh", "-c", healthcheck_command(dockerfile)],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", **env},
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    return result.stdout


@pytest.mark.parametrize("dockerfile_name", ["Dockerfile.gateway", "Dockerfile.standalone"])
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
def test_healthcheck_probes_the_port_the_gateway_listens_on(
    dockerfile_name: str, tmp_path: Path, env: dict[str, str], expected_port: str
) -> None:
    probed_url = url_probed_by_healthcheck(DOCKER_DIR / dockerfile_name, tmp_path, env)
    assert probed_url == f"http://localhost:{expected_port}/health"
