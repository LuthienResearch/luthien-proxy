#!/bin/bash
# Startup script for Luthien Gateway
# Runs migrations (if DATABASE_URL is set) then starts the gateway

set -e

if [ -n "$DATABASE_URL" ]; then
    # SQLite URLs are handled by the Python app itself — skip Postgres migrations
    case "$DATABASE_URL" in
        sqlite*)
            echo "SQLite DATABASE_URL detected, skipping Postgres migrations."
            ;;
        *)
            echo "Running database migrations..."
            export MIGRATIONS_DIR=/app/migrations
            python3 -I /app/docker/with_pg_env.py /app/docker/run-migrations.sh
            echo "Migrations complete."
            ;;
    esac
fi

# PaaS platforms (Railway, Heroku, Render) inject PORT at runtime.
# The app reads GATEWAY_PORT. Bridge here so deploys work without manual config.
export GATEWAY_PORT="${GATEWAY_PORT:-${PORT:-8000}}"

# Start the gateway (--no-dev: don't install dev deps, which fail without .git)
exec uv run --frozen --no-dev --no-sync python -m luthien_proxy.main
