#!/bin/bash
# Startup script for the standalone (all-in-one) Luthien container.
# Starts PostgreSQL, Redis, runs migrations, then starts the gateway.

set -e

PG_BIN="/usr/lib/postgresql/16/bin"
PGDATA="/var/lib/postgresql/data"

# ── Graceful shutdown ─────────────────────────────────────────────
cleanup() {
    echo "==> Shutting down services..."
    kill "$GATEWAY_PID" 2>/dev/null || true
    wait "$GATEWAY_PID" 2>/dev/null || true
    redis-cli shutdown nosave 2>/dev/null || true
    su -s /bin/bash postgres -c "$PG_BIN/pg_ctl stop -D $PGDATA -m fast" 2>/dev/null || true
    echo "==> Shutdown complete."
    exit 0
}
trap cleanup SIGTERM SIGINT

# ── PostgreSQL ────────────────────────────────────────────────────

# Initialise the data directory if this is the first run
if [ ! -s "$PGDATA/PG_VERSION" ]; then
    echo "==> Initialising PostgreSQL data directory..."
    chown -R postgres:postgres "$PGDATA"
    su -s /bin/bash postgres -c "$PG_BIN/initdb -D $PGDATA --auth-local=peer --auth-host=scram-sha-256"
fi

runuser -u postgres -- python3 -I /app/docker/pg_hba_without_trust.py "$PGDATA/pg_hba.conf"

echo "==> Starting PostgreSQL..."
su -s /bin/bash postgres -c "$PG_BIN/pg_ctl -D $PGDATA -l /var/log/postgresql.log start -w"

# Create database and user if they don't exist
PG_USER="${POSTGRES_USER:-luthien}"
PG_DB="${POSTGRES_DB:-luthien_control}"
PG_PASS="${POSTGRES_PASSWORD:-luthien_dev_password}"

PG_USER="$PG_USER" PG_PASS="$PG_PASS" PG_DB="$PG_DB" runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 <<'SQL'
\getenv user PG_USER
\getenv password PG_PASS
\getenv database PG_DB
SELECT NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'user') AS create_user \gset
\if :create_user
CREATE USER :"user" WITH PASSWORD :'password';
\else
ALTER USER :"user" WITH PASSWORD :'password';
\endif
SELECT NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'database') AS create_database \gset
\if :create_database
CREATE DATABASE :"database" OWNER :"user";
\endif
SQL

echo "==> PostgreSQL is ready."

# ── Redis ─────────────────────────────────────────────────────────
REDIS_DATA="/data"
mkdir -p "$REDIS_DATA"
chown -R redis:redis "$REDIS_DATA"
chmod 700 "$REDIS_DATA"

echo "==> Starting Redis..."
setpriv --reuid=redis --regid=redis --init-groups --no-new-privs \
    redis-server --daemonize yes \
    --dir "$REDIS_DATA" \
    --save 60 1 \
    --appendonly yes

# Wait for Redis to accept connections
until redis-cli ping > /dev/null 2>&1; do
    sleep 0.2
done
echo "==> Redis is ready."

# ── Migrations ────────────────────────────────────────────────────
echo "==> Running database migrations..."
export PGHOST="127.0.0.1"
export PGPORT="5432"
export PGUSER="$PG_USER"
export PGPASSWORD="$PG_PASS"
export PGDATABASE="$PG_DB"
export MIGRATIONS_DIR="/app/migrations"
/app/docker/run-migrations.sh
echo "==> Migrations complete."

# ── Gateway ───────────────────────────────────────────────────────
# Wire up localhost connection strings (override any external ones)
DATABASE_URL="$(PG_USER="$PG_USER" PG_PASS="$PG_PASS" PG_DB="$PG_DB" python3 -I -c '
import os
from urllib.parse import quote
user, password, database = (quote(os.environ[name], safe="") for name in ("PG_USER", "PG_PASS", "PG_DB"))
print(f"postgresql://{user}:{password}@127.0.0.1:5432/{database}")
')"
export DATABASE_URL
export REDIS_URL="redis://127.0.0.1:6379"

# PaaS PORT bridging (same as start-gateway.sh)
export GATEWAY_PORT="${GATEWAY_PORT:-${PORT:-8000}}"

echo "==> Starting Luthien gateway on port ${GATEWAY_PORT}..."
HOME=/home/luthien setpriv --reuid=luthien --regid=luthien --init-groups --no-new-privs \
    uv run --frozen --no-dev --no-sync python -m luthien_proxy.main &
GATEWAY_PID=$!
wait $GATEWAY_PID
