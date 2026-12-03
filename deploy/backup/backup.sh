#!/bin/bash
# Encrypted PostgreSQL backups for the control plane (FR-044; 24 h RPO).
#
#   backup.sh once       dump → encrypt → upload, then prune local copies
#   backup.sh schedule   do `once` every day at ATC_BACKUP_AT (UTC), forever
#   backup.sh restore …  hand over to restore.sh (see that file)
#
# The dump is encrypted with `age` to the operator's *public* key before it is
# written anywhere, so neither the VM disk nor the bucket ever holds plaintext,
# and nothing on the VM can decrypt it (the private key stays with the
# operator). The upload step is pluggable (ATC_BACKUP_UPLOAD):
#
#   gcs   POST to the Cloud Storage JSON API with the VM service account's
#         token from the metadata server. The account needs only
#         roles/storage.objectCreator on the bucket; `ifGenerationMatch=0`
#         makes every write a create, never an overwrite.
#   dir   copy into ATC_BACKUP_DIR (a mounted directory) — local rehearsal.
#   none  keep the file in the backups volume only.
#
# Never `set -x` here: the upload's bearer token passes through this shell.
set -euo pipefail

: "${PGHOST:?}" "${PGUSER:?}" "${PGDATABASE:?}"
OUT_DIR=${ATC_BACKUP_LOCAL_DIR:-/backups}
UPLOAD=${ATC_BACKUP_UPLOAD:-gcs}
KEEP_LOCAL_DAYS=${ATC_BACKUP_KEEP_LOCAL_DAYS:-3}
AT=${ATC_BACKUP_AT:-03:15}
PREFIX=${ATC_BACKUP_PREFIX:-atc/}
METADATA=${ATC_BACKUP_METADATA_URL:-http://169.254.169.254/computeMetadata/v1}

log() { printf '{"ts":"%s","logger":"atc.backup","msg":"%s"}\n' "$(date -u +%FT%TZ)" "$*"; }

upload_gcs() {
  local file=$1 name bucket token
  bucket=${ATC_BACKUP_BUCKET:?ATC_BACKUP_BUCKET is required for ATC_BACKUP_UPLOAD=gcs}
  bucket=${bucket#gs://}
  bucket=${bucket%/}
  name="${PREFIX}$(basename "$file")"
  token=$(curl -fsS --max-time 10 -H 'Metadata-Flavor: Google' \
    "$METADATA/instance/service-accounts/default/token" |
    sed -n 's/.*"access_token" *: *"\([^"]*\)".*/\1/p')
  if [ -z "$token" ]; then
    log "upload failed: no service account token from the metadata server"
    return 1
  fi
  # Token via curl's config on stdin, so it is never in argv (ps) or a log.
  printf 'header = "Authorization: Bearer %s"\n' "$token" |
    curl -fsS --max-time 600 -K - -X POST \
      -H 'Content-Type: application/octet-stream' \
      --upload-file "$file" \
      "https://storage.googleapis.com/upload/storage/v1/b/${bucket}/o?uploadType=media&ifGenerationMatch=0&name=${name//\//%2F}" \
      -o /dev/null
  log "uploaded gs://${bucket}/${name}"
}

upload() {
  local file=$1
  case "$UPLOAD" in
    gcs) upload_gcs "$file" ;;
    dir)
      : "${ATC_BACKUP_DIR:?ATC_BACKUP_DIR is required for ATC_BACKUP_UPLOAD=dir}"
      cp "$file" "$ATC_BACKUP_DIR/"
      log "copied to $ATC_BACKUP_DIR/$(basename "$file")"
      ;;
    none) log "upload disabled; kept $file" ;;
    *) log "unknown ATC_BACKUP_UPLOAD=$UPLOAD"; return 2 ;;
  esac
}

once() {
  : "${ATC_BACKUP_AGE_RECIPIENT:?ATC_BACKUP_AGE_RECIPIENT (age public key) is required}"
  local stamp out tmp started
  started=$(date +%s)
  stamp=$(date -u +%Y%m%dT%H%M%SZ)
  out="$OUT_DIR/atc-${stamp}.dump.age"
  tmp="$out.partial"
  mkdir -p "$OUT_DIR"
  # Custom format (compressed, restorable table by table); no owner so a
  # restore into a scratch database under another role works.
  # pipefail: a pg_dump that dies half-way must not leave a valid-looking
  # (encrypted, non-empty) partial file behind.
  if ! pg_dump --format=custom --no-owner --no-privileges |
    age -r "$ATC_BACKUP_AGE_RECIPIENT" > "$tmp" || [ ! -s "$tmp" ]; then
    rm -f "$tmp"
    log "backup failed: pg_dump or age did not complete"
    return 1
  fi
  mv "$tmp" "$out"
  log "wrote $(basename "$out") ($(wc -c < "$out") bytes) in $(( $(date +%s) - started ))s"
  upload "$out"
  find "$OUT_DIR" -maxdepth 1 -name 'atc-*.dump.age' -mtime "+$KEEP_LOCAL_DAYS" -delete
  find "$OUT_DIR" -maxdepth 1 -name 'atc-*.partial' -delete
}

schedule() {
  trap 'log "stopping"; exit 0' TERM INT
  log "scheduled daily at ${AT} UTC (upload: ${UPLOAD})"
  while true; do
    local now next
    now=$(date -u +%s)
    next=$(date -u -d "today ${AT}" +%s)
    [ "$next" -le "$now" ] && next=$(date -u -d "tomorrow ${AT}" +%s)
    sleep $(( next - now )) &
    wait $!
    # A failed night is logged and retried the next night; the runbook's
    # daily check (newest object age) is what notices it.
    # A child process, so `set -e` is in force inside it (bash ignores -e in
    # a function called from an `||` list).
    "$0" once || log "backup failed (exit $?)"
  done
}

case "${1:-once}" in
  once) once ;;
  schedule) schedule ;;
  restore) shift; exec /usr/local/bin/restore.sh "$@" ;;
  *) echo "usage: backup.sh once|schedule|restore <file> <database>" >&2; exit 2 ;;
esac
