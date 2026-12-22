"""A string type for client input that is looked up in or stored in the database."""

from __future__ import annotations

from typing import Annotated

from pydantic import AfterValidator


def _without_nul(value: str) -> str:
    """Reject NUL, which Postgres text columns refuse, so the request fails with 422 instead of a database error."""
    if "\x00" in value:
        raise ValueError("must not contain a NUL character")
    return value


NulFreeStr = Annotated[str, AfterValidator(_without_nul)]

__all__ = ["NulFreeStr"]
