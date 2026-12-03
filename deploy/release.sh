#!/usr/bin/env bash
# Run on the existing VM, as root, under systemd-run (survives SSH disconnects).
# Inputs are code plus the non-secret ATC_* GitHub variables (JSON). Secrets are
# read from Secret Manager here, by the VM's own identity (render_env.py).
set -euo pipefail
umask 077
sha=${1:?commit SHA required}
release=${2:?unique release id required}
archive=${3:?git archive required}
config=${4:?ATC_* variables JSON required}
[[ "$sha" =~ ^[a-f0-9]{40}$ && "$release" =~ ^[a-f0-9]{40}-[0-9]+-[0-9]+$ ]]
[[ "$release" == "$sha-"* && -f "$archive" && -f "$config" ]]
# Compose reads these from the environment before the env file: moved ports
# would break public HTTPS only once Caddy is recreated after the API stopped.
for name in ATC_HTTP_PORT ATC_HTTPS_PORT; do
  if [[ -n "${!name+set}" ]]; then
    echo "$name is rehearsal-only; production publishes 80 and 443" >&2
    exit 1
  fi
done
root=${ATC_DEPLOY_ROOT:-/srv/atc} # Override only for isolated tests/rehearsals.
exec 9>"$root/deploy.lock"
flock -w 1800 9
previous=$(readlink "$root/current")
[[ -f "$previous/deploy/compose.yml" ]]
# Refuse to reuse a partially extracted release; each CI attempt has its own id.
next="$root/releases/$release"
mkdir "$next"
tar -xzf "$archive" --no-same-owner -C "$next"
# Fetches every secret before writing, so a failure leaves shared/ as it was.
# The running container keeps the env it was created with either way.
python3 "$next/deploy/render_env.py" --config "$config" --shared "$root/shared"
export ATC_TAG="$sha" ATC_ENV_FILE="$root/shared/.env" ATC_KEYS_DIR="$root/shared/keys"
dc=(docker compose --project-name atc -f "$next/deploy/compose.yml" --env-file "$root/shared/.env" --profile prod)
old=(docker compose --project-name atc -f "$previous/deploy/compose.yml" --env-file "$root/shared/.env" --profile prod)
container=$("${old[@]}" ps -q atc)
[[ -n "$container" ]]
old_image=$(docker inspect --format '{{.Config.Image}}' "$container")
old_tag=${old_image##*:}
"${dc[@]}" config -q
"${dc[@]}" build atc backup
# A malformed variable (say ATC_SIGNUP_ALLOWLIST) must fail here, while the old
# API still serves, not after the migration where only manual recovery is left.
# atc.serve.options() parses the server's own settings (ATC_WEB_CONCURRENCY,
# ATC_BIND_PORT, ATC_BIND_HOST), which must be the listen address Caddy and the
# healthcheck use; preflight() also checks ATC_BACKUP_AGE_RECIPIENT, which the
# recovery snapshot below encrypts to, asks Cloud Storage whether the VM account
# can create objects in ATC_BACKUP_BUCKET, and logs in to the running database as
# the new ATC_DB_USER, so a bad key or bucket, refused role or password fails
# before the backup and the migration would. preflight() names variables, never
# values.
"${dc[@]}" run --rm --no-deps -T atc python -c 'from atc.serve import preflight; preflight()'
stopped=false
migrated=false
recover() {
  status=$?
  if (( status != 0 )) && $stopped; then
    if $migrated; then
      echo "Release failed after migration; manual recovery required (no schema rollback). Release: $next" >&2
    else
      # Migrations are transactional. Before a successful migration, restarting
      # the old container is safe and does not recreate dependencies.
      ATC_TAG="$old_tag" "${old[@]}" start atc || true
    fi
  fi
  exit "$status"
}
trap recover EXIT
# Stop the scheduler before taking the recovery snapshot and changing schema.
stopped=true
"${old[@]}" stop atc
ATC_TAG="$old_tag" "${old[@]}" run --rm --no-deps backup once
"${dc[@]}" run --rm --no-deps migrate
migrated=true
# Database and volumes stay in place. Migration already ran explicitly above.
"${dc[@]}" up -d --no-deps --wait --wait-timeout 180 atc backup
"${dc[@]}" up -d --no-deps --force-recreate --wait --wait-timeout 90 caddy
curl --fail --silent --show-error --retry 8 --retry-all-errors --retry-delay 5 \
  --max-time 15 https://api.autop.dev/readyz >/dev/null
ln -sfn "$next" "$root/current"
printf '%s\n' "$sha" > "$root/deployed-sha"
echo "Deployed $sha; previous release: $previous"
