#!/usr/bin/env bash
# Run one read-only command on the configured VM through IAP and OS Login,
# retrying a failed attempt with backoff. OS Login can refuse the ephemeral key
# ("Permission denied (publickey)") seconds after an earlier step used it, which
# turned a healthy release red (#72). A transport failure and a failing remote
# command are both nonzero, so every failure is retried; the command must be
# safe to repeat. Only the successful attempt's stdout is printed; the last
# failed attempt's output goes to stderr. Never pass a mutating command.
set -euo pipefail

if [ "$#" -ne 1 ]; then
  echo "usage: $0 <read-only remote command>" >&2
  exit 2
fi

attempts="${ATC_VM_READ_ATTEMPTS:-4}"
delay="${ATC_VM_READ_DELAY:-10}"
case "$attempts$delay" in
  *[!0-9]*)
    echo "ATC_VM_READ_ATTEMPTS and ATC_VM_READ_DELAY must be whole numbers" >&2
    exit 2
    ;;
esac
# Force base 10: Bash arithmetic would read a leading-zero value such as 08 as
# octal and abort mid-retry.
attempts=$((10#$attempts))
delay=$((10#$delay))
attempt=1
vm_ssh="${ATC_VM_SSH_SCRIPT:-$(dirname "$0")/vm-ssh.sh}"
while :; do
  status=0
  # Bound a stalled tunnel or session so it fails into the next attempt.
  output=$(bash "$vm_ssh" "$1") || status=$?
  if [ "$status" -eq 0 ]; then
    if [ -n "$output" ]; then printf '%s\n' "$output"; fi
    exit 0
  fi
  if [ "$attempt" -ge "$attempts" ]; then
    if [ -n "$output" ]; then printf '%s\n' "$output" >&2; fi
    echo "VM read failed after $attempt attempts (exit $status)" >&2
    exit "$status"
  fi
  echo "VM read attempt $attempt failed (exit $status); retrying in ${delay}s" >&2
  sleep "$delay"
  attempt=$((attempt + 1))
  delay=$((delay * 2))
done
