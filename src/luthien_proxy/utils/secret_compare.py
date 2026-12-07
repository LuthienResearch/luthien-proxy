"""Constant-time comparison of secrets that may contain any characters."""

from __future__ import annotations

import secrets


def matches_secret(provided: str, expected: str) -> bool:
    """Return whether ``provided`` equals ``expected``, in constant time.

    ``secrets.compare_digest`` raises TypeError for strings with non-ASCII
    characters; comparing their UTF-8 bytes makes such a value simply not match.
    """
    return secrets.compare_digest(provided.encode("utf-8", "surrogatepass"), expected.encode("utf-8", "surrogatepass"))
