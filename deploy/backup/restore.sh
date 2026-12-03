#!/bin/bash
# Restore an encrypted backup into a database (FR-044; 4 h RTO).
#
#   restore.sh <file.dump.age> <database>
#
# Needs the operator's age identity mounted read-only at ATC_RESTORE_IDENTITY
# (default /run/age/identity); the VM never holds it. Creates <database> if
# missing and restores into it. Refuses the live database unless
# ATC_RESTORE_ALLOW_LIVE=1 — the rehearsal always targets a scratch database,
# a real recovery is a deliberate, separate act (deploy/RUNBOOK.md §Recovery).
# After the restore it prints the schema revision and row counts of the core
# tables so the drill can compare them with the source.
set -euo pipefail

file=${1:?usage: restore.sh <file.dump.age> <database>}
target=${2:?usage: restore.sh <file.dump.age> <database>}
identity=${ATC_RESTORE_IDENTITY:-/run/age/identity}

if ! [[ "$target" =~ ^[a-z_][a-z0-9_]{0,62}$ ]]; then
  echo "database name must match [a-z_][a-z0-9_]*" >&2
  exit 2
fi

if [ "$target" = "${PGDATABASE:-}" ] && [ "${ATC_RESTORE_ALLOW_LIVE:-0}" != 1 ]; then
  echo "refusing to restore into the live database '$target' (set ATC_RESTORE_ALLOW_LIVE=1)" >&2
  exit 2
fi
[ -r "$identity" ] || { echo "age identity not readable at $identity" >&2; exit 2; }
[ -r "$file" ] || { echo "backup file not readable: $file" >&2; exit 2; }

started=$(date +%s)
if ! psql -d postgres -Atqc "SELECT 1 FROM pg_database WHERE datname = '$target'" | grep -q 1; then
  createdb "$target"
fi
# Decrypt to a stream; pg_restore reads the custom format from stdin (single
# job), so no plaintext dump is ever written to disk.
age -d -i "$identity" "$file" |
  pg_restore --no-owner --no-privileges --clean --if-exists --exit-on-error -d "$target"
echo "restored $(basename "$file") into $target in $(( $(date +%s) - started ))s"

psql -d "$target" -Atq <<'SQL'
SELECT 'schema_migrations ' || string_agg(version::text, ',' ORDER BY version) FROM schema_migrations;
SELECT 'tenants '    || count(*) FROM tenants;
SELECT 'workspaces ' || count(*) FROM workspaces;
SELECT 'projects '   || count(*) FROM projects;
SELECT 'runners '    || count(*) FROM runners;
SELECT 'jobs '       || count(*) FROM jobs;
SELECT 'job_events ' || count(*) FROM job_events;
SELECT 'webhook_deliveries ' || count(*) FROM webhook_deliveries;
SQL
