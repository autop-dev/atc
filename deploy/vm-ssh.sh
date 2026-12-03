#!/usr/bin/env bash
# Run one command on the configured VM with the OS Login key and host key created
# by the preceding upload step. gcloud's SSH wrapper reads guest attributes
# once that host is known; the deploy identity intentionally cannot. Sign a
# fresh five-minute certificate directly, then open the IAP tunnel separately
# to preserve both least privilege and strict host-key verification.
set -euo pipefail

if [ "$#" -ne 1 ]; then
  echo "usage: $0 <remote command>" >&2
  exit 2
fi

: "${CLOUDSDK_COMPUTE_ZONE:?CLOUDSDK_COMPUTE_ZONE is required}"
: "${CLOUDSDK_CORE_PROJECT:?CLOUDSDK_CORE_PROJECT is required}"
vm_name="${ATC_VM_NAME:-}"
zone=$CLOUDSDK_COMPUTE_ZONE
project=$CLOUDSDK_CORE_PROJECT
case "$project" in
  *[!A-Za-z0-9._:-]*)
    echo "CLOUDSDK_CORE_PROJECT is unsafe for an SSH certificate path" >&2
    exit 1
    ;;
esac
case "$zone" in
  *[!A-Za-z0-9_-]*)
    echo "CLOUDSDK_COMPUTE_ZONE is unsafe for an SSH certificate path" >&2
    exit 1
    ;;
esac
if [ -z "$vm_name" ] &&
  { [ "${GITHUB_ACTIONS:-}" != "true" ] || [ "${GITHUB_JOB:-}" != "deploy" ]; }; then
  echo "ATC_VM_NAME is required" >&2
  exit 1
fi
port="${ATC_VM_SSH_PORT:-2200}"
case "$port" in
  ''|*[!0-9]*)
    echo "ATC_VM_SSH_PORT must be a whole number" >&2
    exit 2
    ;;
esac
port=$((10#$port))
if [ "$port" -lt 1 ] || [ "$port" -gt 65535 ]; then
  echo "ATC_VM_SSH_PORT must be between 1 and 65535" >&2
  exit 2
fi

key_file="${ATC_VM_SSH_KEY_FILE:-$HOME/.ssh/google_compute_engine}"
known_hosts="${ATC_VM_KNOWN_HOSTS_FILE:-$HOME/.ssh/google_compute_known_hosts}"
public_key_file="${key_file}.pub"
if [ ! -f "$key_file" ] || [ ! -f "$public_key_file" ] || [ ! -f "$known_hosts" ]; then
  echo "the upload step did not create the VM SSH key and known-hosts file" >&2
  exit 1
fi

certificate_file="${ATC_VM_SSH_CERT_FILE:-}"
instance_id=''
if [ -z "$vm_name" ]; then
  # The immutable production workflow names the VM in its preceding upload
  # step. On that job only, recover the same instance from gcloud's fresh OS
  # Login certificate; every direct invocation still requires ATC_VM_NAME.
  if [ "${GITHUB_ACTIONS:-}" != "true" ] || [ "${GITHUB_JOB:-}" != "deploy" ]; then
    echo "ATC_VM_NAME is required" >&2
    exit 1
  fi
  certificates=()
  if [ -n "$certificate_file" ]; then
    certificates+=("$certificate_file")
  else
    for candidate in "$HOME/.ssh/google_compute_engine_cert/${project}_${zone}_"*-cert.pub; do
      [ -e "$candidate" ] || continue
      certificates+=("$candidate")
    done
  fi
  if [ "${#certificates[@]}" -ne 1 ]; then
    echo "ATC_VM_NAME is required; the deploy upload did not identify one instance" >&2
    exit 1
  fi
  certificate_file=${certificates[0]}
  certificate_name=${certificate_file##*/}
  instance_id=${certificate_name#"${project}_${zone}_"}
  instance_id=${instance_id%-cert.pub}
  case "$instance_id" in
    ''|*[!0-9]*)
      echo "ATC_VM_NAME is required; the deploy upload certificate is invalid" >&2
      exit 1
      ;;
  esac
else
  case "$vm_name" in
    *[!A-Za-z0-9._-]*)
      echo "ATC_VM_NAME is unsafe for instance discovery" >&2
      exit 1
      ;;
  esac
fi

os_user=$(gcloud compute os-login describe-profile \
  --format='value(posixAccounts[0].username)')
case "$os_user" in
  ''|*[!A-Za-z0-9_-]*)
    echo "OS Login returned an invalid SSH username" >&2
    exit 1
    ;;
esac

# Listing is deliberate: the custom deploy role has instances.list, not the
# broader instances.get permission. More than one result fails validation.
if [ -n "$vm_name" ]; then
  instance=$(gcloud compute instances list \
    --filter="name=$vm_name AND zone:$zone" --limit=2 \
    --format='value(id,serviceAccounts[0].email)')
else
  instance=$(gcloud compute instances list \
    --filter="id=$instance_id AND zone:$zone" --limit=2 \
    --format='value(name,id,serviceAccounts[0].email)')
fi
if [[ "$instance" == *$'\n'* ]]; then
  echo "instance discovery did not return one numeric id for $vm_name" >&2
  exit 1
fi
if [ -n "$vm_name" ]; then
  IFS=$'\t' read -r instance_id service_account extra <<<"$instance"
else
  IFS=$'\t' read -r vm_name discovered_id service_account extra <<<"$instance"
  if [ "$discovered_id" != "$instance_id" ]; then
    echo "deploy upload instance discovery did not return its numeric id" >&2
    exit 1
  fi
  case "$vm_name" in
    ''|*[!A-Za-z0-9._-]*)
      echo "deploy upload instance discovery returned an invalid VM name" >&2
      exit 1
      ;;
  esac
fi
case "$instance_id" in
  ''|*[!0-9]*)
    echo "instance discovery did not return one numeric id for $vm_name" >&2
    exit 1
    ;;
esac
case "$service_account$extra" in
  *[!A-Za-z0-9._@+-]*)
    echo "instance discovery returned an invalid service account" >&2
    exit 1
    ;;
esac

certificate_file="${certificate_file:-$HOME/.ssh/google_compute_engine_cert/${project}_${zone}_${instance_id}-cert.pub}"
if [ ! -f "$certificate_file" ]; then
  echo "the upload step did not create the VM OS Login certificate" >&2
  exit 1
fi

# OS Login certificates expire after five minutes, independently of the
# uploaded key's longer TTL. Sign before every connection so a release, journal
# read, or retry never relies on the upload certificate still being valid.
region=${zone%-*}
if [ "$region" = "$zone" ] || [ -z "$region" ]; then
  echo "CLOUDSDK_COMPUTE_ZONE does not contain a region" >&2
  exit 1
fi
request=$(jq -nc \
  --arg key "$(<"$public_key_file")" \
  --arg instance "projects/$project/zones/$zone/instances/$instance_id" \
  --arg service_account "$service_account" \
  '{sshPublicKey: $key, computeInstance: $instance}
   + if $service_account == "" then {} else {serviceAccount: $service_account} end')
access_token=$(gcloud auth print-access-token)
response=$(curl --fail --silent --show-error --retry 3 \
  -H "Authorization: Bearer $access_token" \
  -H 'Content-Type: application/json' \
  --data "$request" \
  "https://oslogin.googleapis.com/v1beta/projects/$project/locations/$region:signSshPublicKey")
signed_key=$(jq -er '.signedSshPublicKey | select(type == "string" and length > 0)' \
  <<<"$response")
certificate_tmp=$(mktemp "${certificate_file}.XXXXXX")
printf '%s\n' "$signed_key" >"$certificate_tmp"
chmod 600 "$certificate_tmp"
mv "$certificate_tmp" "$certificate_file"

tunnel_log=$(mktemp "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/atc-iap.XXXXXX")
tunnel_pid=''
cleanup() {
  if [ -n "$tunnel_pid" ]; then
    kill "$tunnel_pid" 2>/dev/null || true
    wait "$tunnel_pid" 2>/dev/null || true
  fi
  rm -f "$tunnel_log"
}
trap cleanup EXIT

gcloud compute start-iap-tunnel "$vm_name" 22 \
  --local-host-port="127.0.0.1:$port" >"$tunnel_log" 2>&1 &
tunnel_pid=$!
if ! timeout 30 bash -c \
  'until nc -z "$1" "$2" >/dev/null 2>&1; do sleep 1; done' _ 127.0.0.1 "$port"; then
  cat "$tunnel_log" >&2
  echo "IAP tunnel did not become ready" >&2
  exit 1
fi
if ! kill -0 "$tunnel_pid" 2>/dev/null; then
  cat "$tunnel_log" >&2
  echo "IAP tunnel exited before the SSH session" >&2
  exit 1
fi

ssh_args=(
  -T -i "$key_file"
  -o BatchMode=yes -o IdentitiesOnly=yes
  -o "CertificateFile=$certificate_file"
  -o "UserKnownHostsFile=$known_hosts"
  -o "HostKeyAlias=compute.$instance_id" -o StrictHostKeyChecking=yes
  -o ConnectTimeout=30 -o ServerAliveInterval=10 -o ServerAliveCountMax=3
)
if [ -n "${ATC_VM_SSH_LOG_FILE:-}" ]; then
  # -E is local OpenSSH output only: a remote command cannot forge the
  # authentication-stage evidence consumed by vm-release.sh.
  ssh_args+=(-v -E "$ATC_VM_SSH_LOG_FILE")
fi
ssh_args+=(-p "$port" "$os_user@127.0.0.1" "$1")
if ssh "${ssh_args[@]}"; then
  status=0
else
  status=$?
fi
if [ "$status" -ne 0 ] && ! kill -0 "$tunnel_pid" 2>/dev/null; then
  cat "$tunnel_log" >&2
fi
exit "$status"
