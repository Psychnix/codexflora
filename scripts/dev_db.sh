#!/usr/bin/env bash
# dev_db.sh — make the local dataset database ready (DS0.2). Idempotent: safe to run any time.
#
#   1. starts PostgreSQL if it is not accepting connections,
#   2. creates a login role named after the current system user (peer auth over the Unix
#      socket, so no password and no secret anywhere),
#   3. creates the database plant_dataset_dev owned by that role,
#   4. copies .env.example to .env if .env is missing.
#
# Run it at the start of any database work. Session start hooks do not fire in every
# Claude Code session layout, so nothing relies on them.
set -euo pipefail

DB_NAME="plant_dataset_dev"
ROLE="$(id -un)"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if ! pg_isready -q 2>/dev/null; then
  echo "[dev_db] starting PostgreSQL..." >&2
  if command -v service >/dev/null 2>&1; then
    service postgresql start >&2 || true
  fi
fi
if ! pg_isready -q 2>/dev/null; then
  echo "[dev_db] ERROR: PostgreSQL is not accepting connections. Start it, then rerun." >&2
  exit 1
fi

# Run admin statements as the postgres superuser (sudo when we are not already postgres).
as_postgres() {
  if [ "$(id -un)" = "postgres" ]; then "$@"; else sudo -u postgres "$@"; fi
}

if [ "$(as_postgres psql -Atqc "SELECT 1 FROM pg_roles WHERE rolname = '$ROLE'")" != "1" ]; then
  echo "[dev_db] creating role $ROLE (peer login, no password)" >&2
  as_postgres createuser --createdb "$ROLE"
fi

if [ "$(as_postgres psql -Atqc "SELECT 1 FROM pg_database WHERE datname = '$DB_NAME'")" != "1" ]; then
  echo "[dev_db] creating database $DB_NAME owned by $ROLE" >&2
  as_postgres createdb --owner "$ROLE" "$DB_NAME"
fi

if [ ! -f "$REPO_ROOT/.env" ]; then
  cp "$REPO_ROOT/.env.example" "$REPO_ROOT/.env"
  echo "[dev_db] wrote .env from .env.example" >&2
fi

echo "[dev_db] ready: database $DB_NAME, role $ROLE" >&2
