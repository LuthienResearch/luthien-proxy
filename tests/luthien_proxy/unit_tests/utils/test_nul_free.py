"""Tests for the NulFreeStr type."""

import pytest
from pydantic import TypeAdapter, ValidationError

from luthien_proxy.utils.nul_free import NulFreeStr

nul_free_str = TypeAdapter(NulFreeStr)


@pytest.mark.parametrize("value", ["", "session-1", "claude-sonnet-4-5", "Zoë 😀 日本", "tab\tand newline\n"])
def test_accepts_text_without_nul(value):
    assert nul_free_str.validate_python(value) == value


@pytest.mark.parametrize("value", ["a\x00b", "\x00", "trailing\x00"])
def test_rejects_nul(value):
    with pytest.raises(ValidationError, match="must not contain a NUL character"):
        nul_free_str.validate_python(value)
