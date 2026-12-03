#!/bin/bash
# Local rehearsal of the production Compose stack (phase 6; FR-042..FR-044).
#
#   deploy/rehearse.sh            build, cold start, checks, backup, restore, teardown
#   KEEP=1 deploy/rehearse.sh     leave the stack running afterwards
#
# Uses ONLY throwaway material generated here: a random DB password, session
# and webhook secrets, three fresh RSA keys, and a fresh age keypair. It never
# reads deploy/.env or deploy/keys/ — the real App keys never enter a local
# container. Runs as Compose project `atc-rehearsal` (its own volumes) on
# non-production ports (HTTP ${REHEARSE_HTTP_PORT:-18080}, HTTPS
# ${REHEARSE_HTTPS_PORT:-18443}); Caddy serves `localhost` from its internal CA.
#
# Measures and prints: image build, cold start (compose up → HTTPS /readyz 200),
# readiness gating across a database outage, backup and restore durations.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
HTTP=${REHEARSE_HTTP_PORT:-18080}
HTTPS=${REHEARSE_HTTPS_PORT:-18443}
FILLER_MB=${REHEARSE_FILLER_MB:-100}
# Under the checkout (gitignored), not $TMPDIR: VM-backed Docker (Colima,
# Docker Desktop) shares the home directory with containers, not /tmp.
mkdir -p "$here/.rehearsal"
work=$(mktemp -d "$here/.rehearsal/run.XXXXXX")
project=atc-rehearsal
base="https://localhost:${HTTPS}"

say() { printf '\n== %s\n' "$*"; }
failures=0
check() {  # $1 = description, $2 = actual, $3 = expected
  if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: got '$2', want '$3'"; failures=$((failures + 1)); fi
}
now() { python3 -c 'import time; print(time.time())'; }
since() { python3 -c "import sys; print(f'{float(sys.argv[2]) - float(sys.argv[1]):.1f}s')" "$1" "$(now)"; }
rand() { openssl rand -hex 32; }

mkdir -p "$work/keys" "$work/backup-target"
for app in atc coder reviewer; do
  openssl genrsa -out "$work/keys/$app.pem" 2048 2>/dev/null
  # Throwaway keys only: readable by the container's uid 10001 without chown.
  # Production keys are 0400 and owned by 10001 (RUNBOOK.md).
  chmod 0644 "$work/keys/$app.pem"
done
db_password=$(rand)
atc_secret=$(rand)

dc() {
  docker compose -p "$project" -f "$here/compose.yml" -f "$work/override.yml" \
    --env-file "$work/env" --profile prod "$@"
}

cleanup() {
  if [ "${KEEP:-0}" = 1 ]; then
    echo "KEEP=1: stack left running; tear down with:"
    echo "  docker compose -p $project -f $here/compose.yml -f $work/override.yml --env-file $work/env --profile prod down -v; rm -rf $work"
  else
    dc down -v --remove-orphans >/dev/null 2>&1 || true
    rm -rf "$work"
  fi
}
trap cleanup EXIT

# An explicit subnet: a developer machine's Docker may have exhausted its
# default address pools (production uses the default network as-is).
cat > "$work/override.yml" <<EOF
networks:
  default:
    ipam:
      config:
        - subnet: ${REHEARSE_SUBNET:-10.231.0.0/24}
services:
  backup:
    environment:
      ATC_BACKUP_DIR: /backup-target
    volumes:
      - $work/backup-target:/backup-target
EOF

say "build images"
t=$(now)
# The env file does not exist yet; build needs none of it beyond what the
# Compose file requires to interpolate.
: > "$work/env"
echo "ATC_API_HOST=localhost" >> "$work/env"
echo "ATC_WEB_ORIGIN=http://127.0.0.1:4173" >> "$work/env"
echo "ATC_DB_PASSWORD=x" >> "$work/env"
dc build --quiet atc backup
echo "build: $(since "$t")"

say "age keypair (throwaway)"
docker run --rm --entrypoint age-keygen autop/atc-backup:local > "$work/age.key" 2>/dev/null
chmod 0600 "$work/age.key"
recipient=$(sed -n 's/^# public key: //p' "$work/age.key")

cat > "$work/env" <<EOF
ATC_API_HOST=localhost
ATC_PUBLIC_URL=${base}
ATC_WEB_ORIGIN=http://127.0.0.1:4173
ATC_HTTP_PORT=${HTTP}
ATC_HTTPS_PORT=${HTTPS}
ATC_ENV_FILE=${work}/env
ATC_KEYS_DIR=${work}/keys
ATC_DB_USER=atc
ATC_DB_PASSWORD=${db_password}
ATC_DB_NAME=atc
ATC_SESSION_SECRET=$(rand)
ATC_APP_ID=1
ATC_APP_SLUG=autop-atc
ATC_PRIVATE_KEY_PATH=/srv/atc/keys/atc.pem
ATC_WEBHOOK_SECRET=${atc_secret}
ATC_CLIENT_ID=Iv1.rehearsal
ATC_CLIENT_SECRET=$(rand)
ATC_CODER_APP_ID=2
ATC_CODER_APP_SLUG=autop-coder
ATC_CODER_BOT_USER_ID=334160847
ATC_CODER_PRIVATE_KEY_PATH=/srv/atc/keys/coder.pem
ATC_CODER_WEBHOOK_SECRET=$(rand)
ATC_REVIEWER_APP_ID=3
ATC_REVIEWER_APP_SLUG=autop-reviewer
ATC_REVIEWER_PRIVATE_KEY_PATH=/srv/atc/keys/reviewer.pem
ATC_REVIEWER_WEBHOOK_SECRET=$(rand)
ATC_BACKUP_UPLOAD=dir
ATC_BACKUP_AGE_RECIPIENT=${recipient}
EOF
chmod 0600 "$work/env"


wait_ready() {  # $1 = expected status, $2 = timeout seconds
  local deadline=$(( $(date +%s) + $2 )) code
  while [ "$(date +%s)" -lt "$deadline" ]; do
    code=$(curl -ks -o /dev/null -w '%{http_code}' "$base/readyz" || true)
    [ "$code" = "$1" ] && return 0
    sleep 1
  done
  echo "timed out waiting for /readyz $1 (last $code)"; return 1
}

say "cold start: compose up → HTTPS /readyz 200"
t=$(now)
dc up -d --quiet-pull 2>&1 | grep -v -e '^ *Container' -e 'Network' -e 'Volume' || true
wait_ready 200 300
cold=$(since "$t")
echo "cold start: $cold"
curl -ks "$base/readyz"; echo
curl -ks "$base/healthz"; echo

say "migrations finished before atc started"
mig_end=$(docker inspect -f '{{.State.FinishedAt}}' "$(dc ps -a -q migrate)")
atc_start=$(docker inspect -f '{{.State.StartedAt}}' "$(dc ps -q atc)")
echo "migrate finished $mig_end (exit $(docker inspect -f '{{.State.ExitCode}}' "$(dc ps -a -q migrate)"))"
echo "atc started      $atc_start"
if [[ "$mig_end" < "$atc_start" ]]; then order=before; else order=after; fi
check "migrate finished before atc started" "$order" before
dc logs --no-log-prefix migrate | tail -1

say "headers"
curl -ks -D - -o /dev/null "$base/healthz" | grep -i -e '^HTTP' -e strict-transport -e x-content-type -e '^server'

say "signed webhook accepted, replay deduplicated, bad signature refused"
send() {  # $1 = body file, $2 = delivery id, $3 = secret, $4 = path
  local sig
  sig=$(openssl dgst -sha256 -hmac "$3" < "$1" | sed 's/^.*= //')
  curl -ks -o /dev/null -w '%{http_code} ' -X POST "$base${4:-/webhooks/github/atc}" \
    -H 'Content-Type: application/json' -H 'X-GitHub-Event: ping' \
    -H "X-GitHub-Delivery: $2" -H "X-Hub-Signature-256: sha256=$sig" \
    --data-binary @"$1"
}
echo '{"zen":"Keep it logically awesome.","hook_id":1}' > "$work/ping.json"
check "signed ping accepted" "$(send "$work/ping.json" rehearsal-1 "$atc_secret")" "200 "
replay=$(curl -ks -X POST "$base/webhooks/github/atc" -H 'X-GitHub-Event: ping' \
  -H 'X-GitHub-Delivery: rehearsal-1' \
  -H "X-Hub-Signature-256: sha256=$(openssl dgst -sha256 -hmac "$atc_secret" < "$work/ping.json" | sed 's/^.*= //')" \
  --data-binary @"$work/ping.json")
check "replayed delivery deduplicated" "$replay" '{"outcome":"duplicate"}'
check "wrong signature refused" "$(send "$work/ping.json" rehearsal-2 wrong-secret)" "401 "

say "body limits: 10 MB webhook reaches atc; 10 MB elsewhere stops at Caddy"
python3 - "$work/big.json" <<'PY'
import json, sys
json.dump({"zen": "x" * (10 * 1024 * 1024), "hook_id": 2}, open(sys.argv[1], "w"))
PY
check "10 MB signed webhook accepted" "$(send "$work/big.json" rehearsal-big "$atc_secret")" "200 "
check "10 MB body elsewhere refused by Caddy" "$(curl -ks -o /dev/null -w '%{http_code}' -X POST \
  "$base/api/runner/v1/register" -H 'Content-Type: application/json' --data-binary @"$work/big.json")" 413

say "no OAuth code/state or query string in any log"
curl -ks -o /dev/null "$base/auth/github/callback?code=CANARYCODE&state=CANARYSTATE"
curl -ks -o /dev/null -D "$work/start.h" "$base/auth/github/start"
state=$(sed -n 's/^[Ll]ocation: .*[?&]state=\([^&[:space:]]*\).*/\1/p' "$work/start.h")
sleep 1
dc logs --no-log-prefix caddy atc > "$work/logs.txt" 2>&1
leaks=0
for needle in CANARYCODE CANARYSTATE "${state:-no-state-seen}" "$atc_secret" "$db_password"; do
  if grep -qF "$needle" "$work/logs.txt"; then echo "LEAK: a canary appears in the logs"; leaks=1; fi
done
check "sign-in start issued a state nonce" "$([ -n "$state" ] && echo yes)" yes
check "no canary in $(wc -l < "$work/logs.txt" | tr -d ' ') caddy+atc log lines" "$leaks" 0
check "every atc log line is JSON" "$(dc logs --no-log-prefix atc | python3 -c '
import json, sys
bad = 0
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        json.loads(line)
    except ValueError:
        bad += 1
print(bad)')" 0

say "readiness gating: database down → Caddy stops routing even /healthz; back → routes again"
wait_code() {  # $1 = path, $2 = expected status, $3 = timeout seconds
  local deadline=$(( $(date +%s) + $3 )) code
  while [ "$(date +%s)" -lt "$deadline" ]; do
    code=$(curl -ks -o /dev/null -w '%{http_code}' "$base$1" || true)
    [ "$code" = "$2" ] && return 0
    sleep 0.5
  done
  echo "timed out waiting for $1 $2 (last $code)"; return 1
}
dc stop postgres >/dev/null 2>&1
t=$(now); wait_code /healthz 503 60; echo "/healthz 503 at the edge after $(since "$t") (atc itself is up)"
dc start postgres >/dev/null 2>&1
t=$(now); wait_code /healthz 200 120; echo "/healthz 200 again after $(since "$t")"
wait_ready 200 60

say "seed ${FILLER_MB} MB of filler rows so backup/restore timings mean something"
dc exec -T postgres psql -U atc -d atc -q -c "CREATE TABLE rehearsal_filler AS
  SELECT g AS id, encode(sha512((random()::text || g)::bytea), 'hex')
    || encode(sha512((random()::text || g)::bytea), 'hex')
    || encode(sha512((random()::text || g)::bytea), 'hex')
    || encode(sha512((random()::text || g)::bytea), 'hex') AS pad
  FROM generate_series(1, ${FILLER_MB} * 2000) g" >/dev/null
dc exec -T postgres psql -U atc -d atc -Atc "SELECT pg_size_pretty(pg_database_size('atc'))"
src_counts=$(dc exec -T postgres psql -U atc -d atc -Atc \
  "SELECT (SELECT count(*) FROM webhook_deliveries) || ' ' || (SELECT count(*) FROM rehearsal_filler)")

say "backup (pg_dump | age → dir upload)"
t=$(now)
dc run --rm -T backup once
backup_time=$(since "$t")
file=$(find "$work/backup-target" -name 'atc-*.dump.age' | head -1)
echo "backup: $backup_time, $(wc -c < "$file") bytes encrypted"
head -c 22 "$file"; echo " (age header: ciphertext only)"

say "restore drill into a scratch database"
if dc run --rm -T -v "$work/age.key:/run/age/identity:ro" -v "$work/backup-target:/restore:ro" \
  backup restore "/restore/$(basename "$file")" atc; then live=restored; else live=refused; fi
check "restore refuses the live database" "$live" refused
t=$(now)
dc run --rm -T -v "$work/age.key:/run/age/identity:ro" -v "$work/backup-target:/restore:ro" \
  backup restore "/restore/$(basename "$file")" atc_restore
restore_time=$(since "$t")
dst_counts=$(dc exec -T postgres psql -U atc -d atc_restore -Atc \
  "SELECT (SELECT count(*) FROM webhook_deliveries) || ' ' || (SELECT count(*) FROM rehearsal_filler)")
echo "source (deliveries filler): $src_counts | restored: $dst_counts"
check "restored row counts match the source" "$dst_counts" "$src_counts"

say "memory"
# shellcheck disable=SC2046 # container ids are single words
docker stats --no-stream --format '{{.Name}} {{.MemUsage}}' $(dc ps -q)

say "summary"
echo "cold start (images built): $cold"
echo "backup:  $backup_time"
echo "restore: $restore_time"
if [ "$failures" -gt 0 ]; then echo "REHEARSAL FAILED ($failures)"; exit 1; fi
echo "REHEARSAL PASSED"
