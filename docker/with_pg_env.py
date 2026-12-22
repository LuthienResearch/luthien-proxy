"""Run a command with libpq's PG* variables taken from DATABASE_URL.

The URL is read the way asyncpg reads it for the gateway, so the migrations
reach the same server, as the same user, with the same TLS settings.

Usage: with_pg_env.py COMMAND [ARG...]
"""

from __future__ import annotations

import os
import re
import sys
from urllib.parse import parse_qs, unquote, urlparse

DEFAULT_PORT = "5432"

TLS_PARAMETER_ENV_VARS = {
    "sslmode": "PGSSLMODE",
    "sslrootcert": "PGSSLROOTCERT",
    "sslcert": "PGSSLCERT",
    "sslkey": "PGSSLKEY",
    "sslcrl": "PGSSLCRL",
    "ssl_min_protocol_version": "PGSSLMINPROTOCOLVERSION",
    "ssl_max_protocol_version": "PGSSLMAXPROTOCOLVERSION",
}

BRACKETED_HOST = re.compile(r"\[([^\]]+)\](?::([0-9]+))?")


class DatabaseUrlError(ValueError):
    """DATABASE_URL can't be turned into PG* variables; the message never contains the URL."""


def split_host_spec(host_spec: str) -> tuple[str, str]:
    """Split one `host[:port]`, `[ipv6][:port]` or `/socket/dir` entry into host and port."""
    if host_spec.startswith("/"):
        return host_spec, ""
    if host_spec.startswith("["):
        match = BRACKETED_HOST.match(host_spec)
        if match is None:
            raise DatabaseUrlError("invalid IPv6 host")
        return match.group(1), match.group(2) or ""
    host, _, port = host_spec.partition(":")
    return host, port


def parse_host_list(host_list: str, ports: list[str], default_port: str, decode: bool) -> tuple[str, str]:
    """Return PGHOST and PGPORT values for a comma-separated host list."""
    host_specs = host_list.split(",")
    if ports and len(ports) != len(host_specs):
        raise DatabaseUrlError("the number of ports does not match the number of hosts")
    hosts = []
    host_ports = []
    for index, host_spec in enumerate(host_specs):
        if not host_spec:
            raise DatabaseUrlError("empty host")
        host, port = split_host_spec(host_spec)
        if decode:
            host, port = unquote(host), unquote(port)
        hosts.append(host)
        host_ports.append(ports[index] if ports else port or default_port)
    return ",".join(hosts), ",".join(validated_port(port) for port in host_ports)


def validated_port(port: str) -> str:
    """Return the port unchanged, or fail if it isn't a number."""
    if not port.isdigit():
        raise DatabaseUrlError("port is not a number")
    return port


def parse_query(query: str) -> dict[str, str]:
    """Decode the query string, keeping the last value of a repeated key like asyncpg does."""
    if not query:
        return {}
    try:
        values = parse_qs(query, strict_parsing=True)
    except ValueError:
        raise DatabaseUrlError("malformed query string") from None
    return {key: value[-1] for key, value in values.items()}


def pg_env_from_database_url(database_url: str, default_port: str) -> dict[str, str]:
    """Map a postgresql:// URL to PG* variables, leaving out what the URL doesn't set."""
    try:
        url = urlparse(database_url)
    except ValueError:
        raise DatabaseUrlError("malformed URL") from None
    if url.scheme not in ("postgresql", "postgres"):
        raise DatabaseUrlError("scheme must be postgresql:// or postgres://")
    query = parse_query(url.query)

    credentials, _, host_list = url.netloc.partition("@") if "@" in url.netloc else ("", "", url.netloc)
    user, _, password = credentials.partition(":")
    env = {}

    if host_list:
        env["PGHOST"], env["PGPORT"] = parse_host_list(host_list, [], default_port, decode=True)
    elif query.get("host"):
        query_ports = query["port"].split(",") if query.get("port") else []
        env["PGHOST"], env["PGPORT"] = parse_host_list(query["host"], query_ports, default_port, decode=False)

    database = unquote(url.path.removeprefix("/")) if url.path else query.get("dbname") or query.get("database")
    if database:
        env["PGDATABASE"] = database
    if user := unquote(user) or query.get("user", ""):
        env["PGUSER"] = user
    if password := unquote(password) or query.get("password", ""):
        env["PGPASSWORD"] = password

    for parameter, env_var in TLS_PARAMETER_ENV_VARS.items():
        if parameter in query:
            env[env_var] = query[parameter]

    if any("\x00" in value for value in env.values()):
        raise DatabaseUrlError("a value contains a NUL character")
    return env


def main(argv: list[str]) -> None:
    """Set the PG* variables from DATABASE_URL, then replace this process with the command."""
    if len(argv) < 2:
        sys.exit(f"usage: {argv[0]} COMMAND [ARG...]")
    try:
        env = pg_env_from_database_url(os.environ.get("DATABASE_URL", ""), os.environ.get("PGPORT", DEFAULT_PORT))
    except DatabaseUrlError as error:
        sys.exit(f"DATABASE_URL can't be used for migrations: {error}")
    os.environ.update(env)
    os.execvp(argv[1], argv[1:])


if __name__ == "__main__":
    main(sys.argv)
