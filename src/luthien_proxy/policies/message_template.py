"""Load-time checks for policy message templates rendered with str.format."""

from __future__ import annotations

import re
import string
from collections.abc import Mapping

_FOUR_OR_MORE_DIGITS = re.compile(r"\d{4,}")


def check_message_template(template: str, sample_values: Mapping[str, object]) -> str:
    """Return `template` if it renders using only `sample_values`' placeholders, else raise ValueError.

    Attribute and index access (`{name.attr}`, `{name[0]}`), positional fields,
    nested fields and very large widths are refused, so a template can only
    insert the documented values.
    """
    allowed = ", ".join(f"{{{name}}}" for name in sample_values)
    try:
        fields = list(string.Formatter().parse(template))
    except ValueError as error:
        raise ValueError(f"invalid template: {error}") from None

    for _, field_name, format_spec, _ in fields:
        if field_name is None:
            continue
        if field_name not in sample_values:
            raise ValueError(f"unknown placeholder {{{field_name}}}; allowed: {allowed}")
        spec = format_spec or ""
        if "{" in spec or _FOUR_OR_MORE_DIGITS.search(spec):
            raise ValueError(f"unsupported format spec for {{{field_name}}}")

    try:
        template.format(**sample_values)
    except (ValueError, TypeError) as error:
        raise ValueError(f"template can't be rendered: {error}") from None
    return template
