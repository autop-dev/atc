#!/usr/bin/env bash
# Run the release command over IAP and OS Login. Retrying a mutating remote
# command is unsafe unless authentication itself proves no session opened, so
# only a public-key refusal proved by OpenSSH's local diagnostic is retried.
# Every other result gets one attempt, including an ambiguous exit 255.
set -euo pipefail

if [ "$#" -ne 1 ]; then
  echo "usage: $0 <release command>" >&2
  exit 2
fi

attempts="${ATC_VM_RELEASE_ATTEMPTS:-4}"
delay="${ATC_VM_RELEASE_DELAY:-10}"
case "$attempts$delay" in
  *[!0-9]*)
    echo "ATC_VM_RELEASE_ATTEMPTS and ATC_VM_RELEASE_DELAY must be whole numbers" >&2
    exit 2
    ;;
esac
attempts=$((10#$attempts))
delay=$((10#$delay))
if [ "$attempts" -lt 1 ]; then
  echo "ATC_VM_RELEASE_ATTEMPTS must be at least 1" >&2
  exit 2
fi

vm_ssh="${ATC_VM_SSH_SCRIPT:-$(dirname "$0")/vm-ssh.sh}"
output_dir=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/atc-release.XXXXXX")
cleanup() {
  rm -rf "$output_dir"
}
trap cleanup EXIT

attempt=1
while :; do
  stdout="$output_dir/stdout-$attempt"
  stderr="$output_dir/stderr-$attempt"
  ssh_log="$output_dir/ssh-$attempt.log"
  stdout_pipe="$stdout.pipe"
  stderr_pipe="$stderr.pipe"
  mkfifo "$stdout_pipe" "$stderr_pipe"
  tee "$stdout" <"$stdout_pipe" &
  stdout_pid=$!
  tee "$stderr" <"$stderr_pipe" >&2 &
  stderr_pid=$!

  status=0
  ATC_VM_SSH_LOG_FILE="$ssh_log" \
    bash "$vm_ssh" "$1" >"$stdout_pipe" 2>"$stderr_pipe" || status=$?
  wait "$stdout_pid" || true
  wait "$stderr_pid" || true
  rm -f "$stdout_pipe" "$stderr_pipe"

  if [ "$status" -eq 0 ]; then
    exit 0
  fi

  # The verbose file is written by the local OpenSSH process, unlike stderr,
  # which a remote command can also write. Both refusal markers and the absence
  # of an authenticated-session marker are required before retrying a mutation.
  if [ "$status" -ne 255 ] || [ -s "$stdout" ] || [ ! -f "$ssh_log" ] ||
    ! grep -Fq 'No more authentication methods to try.' "$ssh_log" ||
    ! grep -Eq $'^[A-Za-z0-9_-]+@127[.]0[.]0[.]1: Permission denied [(]publickey[)][.]\r?$' "$ssh_log" ||
    grep -Fq 'Authenticated to 127.0.0.1' "$ssh_log"; then
    exit "$status"
  fi
  if [ "$attempt" -ge "$attempts" ]; then
    echo "VM release authentication failed after $attempt attempts (exit $status)" >&2
    exit "$status"
  fi

  echo "VM release authentication attempt $attempt was refused; retrying in ${delay}s" >&2
  sleep "$delay"
  attempt=$((attempt + 1))
  delay=$((delay * 2))
done
