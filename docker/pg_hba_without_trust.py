"""Switch every ``trust`` line of a pg_hba.conf to password or peer authentication.

Data directories made by older standalone images were initialised with initdb's
default ``trust`` lines, which let any local process connect as any role.

Usage: pg_hba_without_trust.py PG_HBA_CONF
"""

from __future__ import annotations

import re
import sys

LOCAL_METHOD = "peer"
HOST_METHOD = "scram-sha-256"
FIELD = re.compile(r"\S+")


def _replace_trust(line: str) -> str:
    fields = list(FIELD.finditer(line))
    if not fields:
        return line
    connection_type = fields[0].group()
    if connection_type == "local":
        method_positions, method = (3,), LOCAL_METHOD
    elif connection_type.startswith("host"):
        method_positions, method = (4, 5), HOST_METHOD
    else:
        return line
    for position in method_positions:
        if position < len(fields) and fields[position].group() == "trust":
            field = fields[position]
            return line[: field.start()] + method + line[field.end() :]
    return line


def without_trust(pg_hba: str) -> str:
    """Return pg_hba.conf text with ``trust`` replaced: peer for local lines, scram-sha-256 for host lines."""
    return "".join(_replace_trust(line) for line in pg_hba.splitlines(keepends=True))


def main(argv: list[str]) -> None:
    """Rewrite the file in place, keeping its owner and mode."""
    if len(argv) != 2:
        sys.exit(f"usage: {argv[0]} PG_HBA_CONF")
    with open(argv[1], "r+", encoding="utf-8") as pg_hba_file:
        original = pg_hba_file.read()
        updated = without_trust(original)
        if updated == original:
            return
        pg_hba_file.seek(0)
        pg_hba_file.write(updated)
        pg_hba_file.truncate()
    print("==> Replaced trust authentication in pg_hba.conf")


if __name__ == "__main__":
    main(sys.argv)
