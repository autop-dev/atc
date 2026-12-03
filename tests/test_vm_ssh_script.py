"""deploy/vm-ssh.sh refreshes OS Login certificates without guest reads."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "vm-ssh.sh"
VM_SCRIPTS = [
    SCRIPT,
    ROOT / "deploy" / "vm-read.sh",
    ROOT / "deploy" / "vm-release.sh",
]


@pytest.fixture
def vm_ssh(tmp_path):
    binaries = tmp_path / "bin"
    binaries.mkdir()
    calls = tmp_path / "calls"
    home = tmp_path / "home"
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True)
    (ssh_dir / "google_compute_engine").write_text("key")
    (ssh_dir / "google_compute_engine.pub").write_text("public key")
    (ssh_dir / "google_compute_known_hosts").write_text("known host")
    certificate_dir = ssh_dir / "google_compute_engine_cert"
    certificate_dir.mkdir()
    certificate = (
        certificate_dir / "autopilot-88d34_us-central1-a_2274119095296492238-cert.pub"
    )
    certificate.write_text("certificate")

    (binaries / "gcloud").write_text(
        """#!/bin/bash
printf 'gcloud %s\\n' "$*" >> "$CALLS"
case "$*" in
  "compute os-login describe-profile "*)
    printf '%s\\n' "${OS_USER:-sa_123456}"
    ;;
  "compute instances list --filter=id="*)
    instance_id="${INSTANCE_ID:-2274119095296492238}"
    service_account="${SERVICE_ACCOUNT:-atc-vm@autopilot-88d34.iam.gserviceaccount.com}"
    printf 'atc-api\t%s\t%s\n' "$instance_id" "$service_account"
    ;;
  "compute instances list "*)
    instance_id="${INSTANCE_ID:-2274119095296492238}"
    service_account="${SERVICE_ACCOUNT:-atc-vm@autopilot-88d34.iam.gserviceaccount.com}"
    printf '%s\\t%s\\n' "$instance_id" "$service_account"
    ;;
  "auth print-access-token")
    printf 'access-token\\n'
    ;;
  "compute start-iap-tunnel "*)
    trap 'printf "tunnel stopped\\n" >> "$CALLS"; exit 0' TERM INT
    printf 'tunnel ready\\n' >> "$CALLS"
    while :; do /bin/sleep 0.1; done
    ;;
  *)
    echo "unexpected gcloud call" >&2
    exit 90
    ;;
esac
"""
    )
    (binaries / "curl").write_text(
        """#!/bin/bash
printf 'curl sign certificate\\n' >> "$CALLS"
case "$*" in
  *"Authorization: Bearer access-token"*"https://oslogin.googleapis.com/v1beta/projects/autopilot-88d34/locations/us-central1:signSshPublicKey")
    printf '{"signedSshPublicKey":"fresh certificate"}\\n'
    ;;
  *)
    echo "unexpected certificate request" >&2
    exit 91
    ;;
esac
"""
    )
    (binaries / "jq").write_text(
        """#!/bin/bash
case "$1" in
  -nc)
    printf '{"sshPublicKey":"public key",'
    printf '"computeInstance":"projects/autopilot-88d34/zones/'
    printf 'us-central1-a/instances/2274119095296492238",'
    printf '"serviceAccount":"atc-vm@autopilot-88d34.iam.gserviceaccount.com"}\\n'
    ;;
  -er)
    grep -q '"signedSshPublicKey":"fresh certificate"'
    printf 'fresh certificate\\n'
    ;;
  *)
    exit 92
    ;;
esac
"""
    )
    (binaries / "nc").write_text(
        """#!/bin/bash
grep -q '^tunnel ready$' "$CALLS"
"""
    )
    (binaries / "ssh").write_text(
        """#!/bin/bash
printf 'ssh %s\\n' "$*" >> "$CALLS"
echo "${SSH_OUTPUT:-remote output}"
exit "${SSH_STATUS:-0}"
"""
    )
    for path in binaries.iterdir():
        path.chmod(0o755)

    def run(*args, **env):
        process_env = dict(
            os.environ,
            PATH=f"{binaries}:{os.environ['PATH']}",
            HOME=str(home),
            RUNNER_TEMP=str(tmp_path),
            CALLS=str(calls),
            ATC_VM_NAME="atc-api",
            CLOUDSDK_COMPUTE_ZONE="us-central1-a",
            CLOUDSDK_CORE_PROJECT="autopilot-88d34",
        )
        process_env.pop("ATC_VM_SSH_LOG_FILE", None)
        process_env.update(env)
        result = subprocess.run(
            ["bash", str(SCRIPT), *args],
            env=process_env,
            text=True,
            capture_output=True,
        )
        lines = calls.read_text().splitlines() if calls.exists() else []
        return result, lines

    return run


def test_it_uses_the_uploaded_key_and_strict_known_host(vm_ssh):
    result, calls = vm_ssh("sudo true")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "remote output\n"
    assert calls[0].startswith("gcloud compute os-login describe-profile ")
    assert calls[1].startswith("gcloud compute instances list ")
    assert "--filter=name=atc-api AND zone:us-central1-a" in calls[1]
    assert calls[2] == "gcloud auth print-access-token"
    assert calls[3] == "curl sign certificate"
    assert calls[4] == (
        "gcloud compute start-iap-tunnel atc-api 22 --local-host-port=127.0.0.1:2200"
    )
    assert calls[5] == "tunnel ready"
    ssh = calls[6]
    assert ssh.startswith("ssh -T -i ")
    assert "-o CertificateFile=" in ssh
    assert "google_compute_engine_cert/" in ssh
    assert "autopilot-88d34_us-central1-a_2274119095296492238-cert.pub" in ssh
    assert "-o HostKeyAlias=compute.2274119095296492238" in ssh
    assert "-o StrictHostKeyChecking=yes" in ssh
    assert "-o UserKnownHostsFile=" in ssh
    assert "-v -E" not in ssh
    assert "-p 2200 sa_123456@127.0.0.1 sudo true" in ssh
    assert calls[-1] == "tunnel stopped"


def test_it_refreshes_an_expired_certificate_before_connecting(vm_ssh, tmp_path):
    certificate = tmp_path / "expired-cert.pub"
    certificate.write_text("expired certificate")

    result, calls = vm_ssh("sudo true", ATC_VM_SSH_CERT_FILE=str(certificate))

    assert result.returncode == 0, result.stderr
    assert certificate.read_text() == "fresh certificate\n"
    assert calls.index("curl sign certificate") < next(
        index for index, call in enumerate(calls) if call.startswith("ssh ")
    )


def test_it_propagates_the_ssh_status_and_stops_the_tunnel(vm_ssh):
    result, calls = vm_ssh("false", SSH_STATUS="37", SSH_OUTPUT="failed")
    assert result.returncode == 37
    assert result.stdout == "failed\n"
    assert calls[-1] == "tunnel stopped"


def test_it_can_write_a_local_ssh_diagnostic_for_release_classification(
    vm_ssh, tmp_path
):
    ssh_log = tmp_path / "ssh.log"

    result, calls = vm_ssh("sudo true", ATC_VM_SSH_LOG_FILE=str(ssh_log))

    assert result.returncode == 0, result.stderr
    ssh = next(call for call in calls if call.startswith("ssh "))
    assert f"-v -E {ssh_log}" in ssh


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"OS_USER": "not a user"}, "invalid SSH username"),
        ({"INSTANCE_ID": "123\n456"}, "one numeric id"),
    ],
)
def test_it_refuses_ambiguous_discovery_before_opening_a_tunnel(vm_ssh, env, message):
    result, calls = vm_ssh("true", **env)
    assert result.returncode == 1
    assert message in result.stderr
    assert not any("start-iap-tunnel" in call for call in calls)
    assert not any(call.startswith("ssh ") for call in calls)


def test_it_requires_the_upload_artifacts(vm_ssh, tmp_path):
    result, calls = vm_ssh("true", ATC_VM_SSH_KEY_FILE=str(tmp_path / "missing-key"))
    assert result.returncode == 1
    assert "upload step did not create" in result.stderr
    assert calls == []


def test_it_requires_the_os_login_certificate(vm_ssh, tmp_path):
    result, calls = vm_ssh("true", ATC_VM_SSH_CERT_FILE=str(tmp_path / "missing"))
    assert result.returncode == 1
    assert "did not create the VM OS Login certificate" in result.stderr
    assert not any("start-iap-tunnel" in call for call in calls)
    assert not any(call.startswith("ssh ") for call in calls)


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"ATC_VM_NAME": ""}, "ATC_VM_NAME is required"),
        ({"CLOUDSDK_CORE_PROJECT": ""}, "CORE_PROJECT"),
        ({"CLOUDSDK_COMPUTE_ZONE": ""}, "CLOUDSDK_COMPUTE_ZONE is required"),
        ({"CLOUDSDK_CORE_PROJECT": "../project"}, "CORE_PROJECT"),
        ({"CLOUDSDK_COMPUTE_ZONE": "../zone"}, "COMPUTE_ZONE"),
    ],
)
def test_it_rejects_unsafe_certificate_path_inputs(vm_ssh, env, message):
    result, calls = vm_ssh("true", **env)
    assert result.returncode == 1
    assert message in result.stderr
    assert not any("start-iap-tunnel" in call for call in calls)
    assert not any(call.startswith("ssh ") for call in calls)


@pytest.mark.parametrize("script", VM_SCRIPTS, ids=lambda path: path.name)
def test_each_vm_script_names_a_missing_deployment_coordinate(script):
    env = dict(
        os.environ,
        ATC_VM_NAME="vm-name",
        CLOUDSDK_COMPUTE_ZONE="us-central1-a",
        CLOUDSDK_CORE_PROJECT="project-id",
        ATC_VM_READ_ATTEMPTS="1",
        ATC_VM_RELEASE_ATTEMPTS="1",
    )
    env.pop("ATC_VM_NAME")
    env.pop("ATC_VM_SSH_SCRIPT", None)

    result = subprocess.run(
        ["bash", str(script), "true"], env=env, text=True, capture_output=True
    )

    assert result.returncode != 0
    assert "ATC_VM_NAME is required" in result.stderr


def test_unchanged_deploy_job_recovers_target_from_upload_certificate(vm_ssh):
    result, calls = vm_ssh(
        "sudo true", ATC_VM_NAME="", GITHUB_ACTIONS="true", GITHUB_JOB="deploy"
    )

    assert result.returncode == 0, result.stderr
    discovery = next(call for call in calls if "compute instances list" in call)
    assert "--filter=id=2274119095296492238 AND zone:us-central1-a" in discovery
    assert any("compute start-iap-tunnel atc-api 22" in call for call in calls)


@pytest.mark.parametrize("port", ["nope", "0", "65536"])
def test_it_rejects_an_invalid_local_port(vm_ssh, port):
    result, calls = vm_ssh("true", ATC_VM_SSH_PORT=port)
    assert result.returncode == 2
    assert calls == []


def test_it_requires_exactly_one_remote_command(vm_ssh):
    result, calls = vm_ssh()
    assert result.returncode == 2
    assert calls == []
