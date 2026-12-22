"""Tests for policy message template checks."""

from __future__ import annotations

import pytest

from luthien_proxy.policies.message_template import check_message_template

SAMPLES = {"tool_name": "Bash", "probability": 0.5}


@pytest.mark.parametrize(
    "template",
    [
        "Blocked {tool_name} at {probability:.2f}",
        "Blocked {tool_name!r} ({probability:>8.3f})",
        "Literal braces {{like this}} and {tool_name}",
        "No placeholders at all",
        "",
    ],
)
def test_templates_using_only_the_documented_values_are_accepted(template):
    assert check_message_template(template, SAMPLES) == template


@pytest.mark.parametrize(
    ("template", "message"),
    [
        ("Blocked: {reason}", r"unknown placeholder \{reason\}"),
        ("Blocked: {}", r"unknown placeholder \{\}"),
        ("Blocked: {0}", r"unknown placeholder \{0\}"),
        ("{tool_name.__class__.__mro__}", r"unknown placeholder \{tool_name.__class__.__mro__\}"),
        ("{tool_name[0]}", r"unknown placeholder \{tool_name\[0\]\}"),
        ("{probability:{tool_name}}", "unsupported format spec"),
        ("{tool_name:>99999}", "unsupported format spec"),
        ("{probability:.5000f}", "unsupported format spec"),
        ("{probability:d}", "can't be rendered"),
        ("{tool_name!x}", "can't be rendered"),
        ("Unclosed {tool_name", "invalid template"),
        ("Stray } brace", "invalid template"),
    ],
)
def test_templates_that_could_fail_or_reach_beyond_the_values_are_rejected(template, message):
    with pytest.raises(ValueError, match=message):
        check_message_template(template, SAMPLES)


def test_error_lists_the_allowed_placeholders():
    with pytest.raises(ValueError, match=r"allowed: \{tool_name\}, \{probability\}"):
        check_message_template("{reason}", SAMPLES)
