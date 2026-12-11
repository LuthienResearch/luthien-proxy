"""Tests for constant-time secret comparison."""

import pytest

from luthien_proxy.utils.secret_compare import matches_secret


@pytest.mark.parametrize(
    ("provided", "expected", "result"),
    [
        ("secret-key", "secret-key", True),
        ("secret-kez", "secret-key", False),
        ("", "secret-key", False),
        ("café", "secret-key", False),
        ("café", "café", True),
        ("café", "cafe", False),
        ("\ud800", "secret-key", False),
    ],
)
def test_matches_secret(provided, expected, result):
    assert matches_secret(provided, expected) is result
