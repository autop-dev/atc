"""Exercise release ordering and failure recovery without Docker or live I/O."""

import json
import os
import re
import subprocess
import sys
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from psycopg.conninfo import make_conninfo

from atc import serve
from tests.conftest import TEST_DATABASE_URL, requires_db

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "release.sh"
# A public key from age-keygen (the private half was discarded).
AGE_RECIPIENT = "age1f4ry9twyw4r9xvjy8xyjpdl97j68wz7ep2k7cdryv57e0eex2eysyzhf08"
SHA = "a" * 40


@pytest.fixture
def release(tmp_path):
    root = tmp_path / "srv"
    old = root / "releases" / "old"
    (old / "deploy").mkdir(parents=True)
    (old / "deploy" / "compose.yml").touch()
    (root / "shared").mkdir()
    (root / "shared" / ".env").touch()
    (root / "current").symlink_to(old)
    source = tmp_path / "source"
    (source / "deploy").mkdir(parents=True)
    (source / "deploy" / "compose.yml").touch()
    (source / "deploy" / "render_env.py").touch()
    archive = tmp_path / "release.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(source / "deploy", arcname="deploy")
    config = tmp_path / "atc-config.json"
    config.write_text("{}")
    binaries = tmp_path / "bin"
    binaries.mkdir()
    log = tmp_path / "calls"
    for name, body in {
        "flock": "exit 0",
        "curl": 'exit "${FAIL_CURL:-0}"',
        "python3": 'echo "render $*" >> "$CALLS"; exit "${FAIL_RENDER:-0}"',
        "docker": """echo "$*" >> "$CALLS"
case "$*" in
  *"ps -q atc"*) echo container ;;
  "inspect --format {{.Config.Image}} container") echo autop/atc:old ;;
  *"build atc backup"*) exit "${FAIL_BUILD:-0}" ;;
  *"run --rm --no-deps -T atc python"*) exit "${FAIL_SETTINGS:-0}" ;;
  *"run --rm --no-deps backup once"*) exit "${FAIL_BACKUP:-0}" ;;
  *"run --rm --no-deps migrate"*) exit "${FAIL_MIGRATE:-0}" ;;
  *"up -d --no-deps --wait --wait-timeout 180 atc backup"*) exit "${FAIL_START:-0}" ;;
esac
exit 0""",
    }.items():
        path = binaries / name
        path.write_text("#!/bin/bash\n" + body + "\n")
        path.chmod(0o755)

    def run(**overrides):
        env = dict(
            os.environ,
            PATH=f"{binaries}:{os.environ['PATH']}",
            ATC_DEPLOY_ROOT=str(root),
            CALLS=str(log),
            **overrides,
        )
        result = subprocess.run(
            ["bash", str(SCRIPT), SHA, SHA + "-1-1", str(archive), str(config)],
            env=env,
            text=True,
            capture_output=True,
        )
        return result, log.read_text() if log.exists() else "", root

    return run


def test_release_backs_up_stops_migrates_and_publishes_after_health(release):
    result, calls, root = release()
    assert result.returncode == 0, result.stderr
    steps = [
        "render ",
        "config -q",
        "build atc backup",
        "run --rm --no-deps -T atc python",
        "stop atc",
        "run --rm --no-deps backup once",
        "run --rm --no-deps migrate",
        "up -d --no-deps --wait --wait-timeout 180 atc backup",
        "up -d --no-deps --force-recreate --wait --wait-timeout 90 caddy",
    ]
    positions = [calls.index(step) for step in steps]
    assert positions == sorted(positions)
    assert (root / "current").resolve().name == SHA + "-1-1"
    assert (root / "deployed-sha").read_text().strip() == SHA


@pytest.mark.parametrize("failure", ["FAIL_BACKUP", "FAIL_MIGRATE"])
def test_pre_migration_failure_restarts_previous_release(release, failure):
    result, calls, root = release(**{failure: "1"})
    assert result.returncode != 0
    assert "start atc" in calls
    assert (root / "current").resolve().name == "old"
    assert not (root / "deployed-sha").exists()


@pytest.mark.parametrize("failure", ["FAIL_START", "FAIL_CURL"])
def test_post_migration_failure_never_rolls_back_schema(release, failure):
    result, calls, root = release(**{failure: "1"})
    assert result.returncode != 0
    assert "start atc" not in calls
    assert (root / "current").resolve().name == "old"
    assert not (root / "deployed-sha").exists()
    assert "manual recovery" in result.stderr


def test_build_failure_leaves_running_release_alone(release):
    result, calls, root = release(FAIL_BUILD="1")
    assert result.returncode != 0
    assert "stop atc" not in calls
    assert (root / "current").resolve().name == "old"


@pytest.mark.parametrize("name", ["ATC_HTTP_PORT", "ATC_HTTPS_PORT"])
def test_moved_public_port_fails_before_stopping_the_api(release, name):
    # SC-004: Compose would publish Caddy on this port, breaking public HTTPS
    # only when Caddy is recreated after the old API stopped.
    result, calls, root = release(**{name: "8443"})
    assert result.returncode == 1
    assert name in result.stderr and "8443" not in result.stderr
    assert "stop atc" not in calls
    assert "migrate" not in calls
    assert (root / "current").resolve().name == "old"


def test_release_renders_from_uploaded_config_into_shared(release):
    result, calls, root = release()
    assert result.returncode == 0, result.stderr
    (line,) = [c for c in calls.splitlines() if c.startswith("render ")]
    assert line.endswith(
        f"--config {root.parent / 'atc-config.json'} --shared {root / 'shared'}"
    )
    assert f"releases/{SHA}-1-1/deploy/render_env.py" in line


@pytest.mark.parametrize("failure", ["FAIL_RENDER", "FAIL_SETTINGS"])
def test_bad_configuration_fails_before_stopping_the_api(release, failure):
    # A missing secret or a malformed variable must never cost an outage.
    result, calls, root = release(**{failure: "1"})
    assert result.returncode != 0
    assert "stop atc" not in calls
    assert "migrate" not in calls
    assert (root / "current").resolve().name == "old"


def test_ci_collects_atc_variables_and_passes_them_to_release():
    # C46: CI uploads the ATC_* repository variables, never a secret, and the
    # deploy job keeps its OIDC identity without a GitHub environment.
    ci = (SCRIPT.parents[1] / ".github" / "workflows" / "ci.yml").read_text()
    assert "name: Collect non-secret production configuration" in ci
    assert "toJSON(vars)" in ci
    assert 'startswith("ATC_")' in ci
    scp = ci.split("gcloud compute scp", 1)[1].split("atc-api:~/", 1)[0]
    assert "atc-config.json" in scp
    (command,) = [
        line for line in ci.splitlines() if r"bash \"\$HOME/release.sh" in line
    ]
    assert command.rstrip().endswith(r'\"\$HOME/atc-config.json\""')
    deploy = ci.split("\n  deploy:\n", 1)[1]
    assert "environment:" not in deploy


def _preflight_runner(clean_env):
    # The exact command release.sh runs in the new image.
    (code,) = re.findall(r"-T atc python -c '([^']+)'", SCRIPT.read_text())

    def preflight(**extra):
        env = {
            "PATH": os.environ["PATH"],
            **clean_env,
            "ATC_BACKUP_AGE_RECIPIENT": AGE_RECIPIENT,
            # The bucket check asks Cloud Storage; it has its own tests below.
            "ATC_BACKUP_UPLOAD": "none",
            **extra,
        }
        return subprocess.run(
            [sys.executable, "-c", code],
            cwd=SCRIPT.parents[1],
            env=env,
            text=True,
            capture_output=True,
        )

    return preflight


def test_settings_preflight_refuses_a_malformed_server_setting(clean_env):
    # SC-004: serve.py parses ATC_WEB_CONCURRENCY, ATC_BIND_PORT and
    # ATC_BIND_HOST itself; the preflight run in the new image must refuse a
    # bad value while the old API still serves.
    preflight = _preflight_runner(clean_env)
    assert preflight(ATC_WEB_CONCURRENCY="2").returncode == 0
    assert preflight(ATC_BIND_PORT="8000").returncode == 0
    assert preflight(ATC_BIND_HOST="0.0.0.0").returncode == 0
    for name, bad in (
        ("ATC_WEB_CONCURRENCY", "two"),
        ("ATC_WEB_CONCURRENCY", "0"),
        # Caddy proxies to atc:8000 and the healthcheck asks 127.0.0.1:8000.
        ("ATC_BIND_PORT", "8080"),
        ("ATC_BIND_PORT", "65535"),
        # Bindable, but container loopback only: Caddy could never reach it.
        ("ATC_BIND_HOST", "127.0.0.1"),
        ("ATC_BIND_HOST", "::1"),
        ("ATC_BIND_HOST", "localhost"),
        # IPv6-only under one worker (asyncio sets IPV6_V6ONLY): the healthcheck
        # asks 127.0.0.1:8000 and would fail after the old API stopped.
        ("ATC_BIND_HOST", "::"),
        # Uvicorn cannot bind past 65535, only after the old API stopped.
        ("ATC_BIND_PORT", "65536"),
        ("ATC_BIND_PORT", "0"),
        # Uvicorn cannot resolve these either, again only after the stop.
        ("ATC_BIND_HOST", "bad host"),
        ("ATC_BIND_HOST", ""),
        ("ATC_BIND_HOST", "no-such-host.invalid"),
        # Well-formed but no interface here has it (TEST-NET-1): uvicorn's
        # bind would fail after the old API stopped.
        ("ATC_BIND_HOST", "192.0.2.1"),
    ):
        result = preflight(**{name: bad})
        assert result.returncode != 0
        assert name in result.stderr


def test_settings_preflight_refuses_a_bad_backup_recipient(clean_env):
    # SC-004: the recovery snapshot encrypts to ATC_BACKUP_AGE_RECIPIENT only
    # after the old API stopped, so a bad key must fail the preflight first.
    preflight = _preflight_runner(clean_env)
    assert preflight().returncode == 0
    flipped = AGE_RECIPIENT[:-1] + ("q" if AGE_RECIPIENT[-1] != "q" else "p")
    for bad in (
        "",
        "age1...",  # .env.example's placeholder
        flipped,  # one mistyped character: the checksum fails
        AGE_RECIPIENT[:-1],  # truncated by a copy-paste
        AGE_RECIPIENT + "q",
        "AGE-SECRET-KEY-1" + AGE_RECIPIENT[4:].upper(),  # the private key
        AGE_RECIPIENT.replace("age1", "agf1", 1),
        AGE_RECIPIENT.upper(),  # valid Bech32, but `age -r` refuses it
        AGE_RECIPIENT[:10] + AGE_RECIPIENT[10:].upper(),  # mixed case
        AGE_RECIPIENT[:10] + "b" + AGE_RECIPIENT[11:],  # outside the charset
    ):
        result = preflight(ATC_BACKUP_AGE_RECIPIENT=bad)
        assert result.returncode == 1, bad
        assert result.stderr == (
            "settings preflight failed (SettingError): ATC_BACKUP_AGE_RECIPIENT\n"
        )


@pytest.fixture
def cloud(monkeypatch):
    """A metadata server and Cloud Storage's testIamPermissions on loopback."""
    state = {"token": True, "buckets": {"atc-backups": 200}, "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state["requests"].append((self.path, dict(self.headers)))
            if self.path.startswith("/metadata/"):
                ok = state["token"] and self.headers["Metadata-Flavor"] == "Google"
                status, body = (200, {"access_token": "tok"}) if ok else (404, {})
            else:
                bucket = self.path.split("/b/", 1)[1].split("/", 1)[0]
                status = state["buckets"].get(bucket, 404)
                granted = ["storage.objects.create"] if status == 200 else []
                if status == "empty":
                    status = 200
                body = {"permissions": granted} if granted else {}
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(serve, "_METADATA", base + "/metadata")
    monkeypatch.setattr(serve, "_STORAGE", base + "/storage")
    yield state
    server.shutdown()
    server.server_close()


def _bucket_preflight(clean_env, capsys, **extra):
    env = {**clean_env, "ATC_BACKUP_AGE_RECIPIENT": AGE_RECIPIENT, **extra}
    try:
        serve.preflight(env)
    except SystemExit as exc:
        return exc.code, capsys.readouterr()
    return 0, capsys.readouterr()


def test_settings_preflight_checks_the_backup_bucket(clean_env, capsys, cloud):
    # SC-004: the recovery snapshot uploads only after the old API stopped; a
    # bucket the VM account can write passes, asked by name with its token.
    code, out = _bucket_preflight(
        clean_env, capsys, ATC_BACKUP_BUCKET="gs://atc-backups/"
    )
    assert code == 0, out.err
    (token, (path, headers)) = cloud["requests"]
    assert token[0] == "/metadata/instance/service-accounts/default/token"
    assert path == (
        "/storage/b/atc-backups/iam/testPermissions?permissions=storage.objects.create"
    )
    assert headers["Authorization"] == "Bearer tok"


@pytest.mark.parametrize(
    "bucket, state",
    [
        ("gs://atc-no-such-bucket", {}),  # 404: does not exist
        ("gs://atc-someone-elses", {"atc-someone-elses": 403}),
        ("gs://atc-read-only", {"atc-read-only": "empty"}),  # 200, no create
        ("gs://atc-backups", {"token": False}),  # no VM token to upload with
        ("", {}),
        ("gs://", {}),
        ("gs://Bad Bucket/x", {}),
    ],
)
def test_settings_preflight_refuses_an_unusable_backup_bucket(
    clean_env, capsys, cloud, bucket, state
):
    # SC-004: these failed `backup once` after `stop atc`; now the preflight
    # fails while the old API serves, naming variables, never the bucket.
    cloud["token"] = state.pop("token", True)
    cloud["buckets"].update(state)
    code, out = _bucket_preflight(clean_env, capsys, ATC_BACKUP_BUCKET=bucket)
    assert code == 1
    assert out.err == (
        "settings preflight failed (SettingError): "
        "ATC_BACKUP_BUCKET, ATC_BACKUP_UPLOAD\n"
    )
    assert out.out == ""
    if name := bucket.removeprefix("gs://"):
        assert name not in out.err


@pytest.mark.parametrize("upload", ["dir", "none"])
def test_settings_preflight_skips_the_bucket_without_gcs_upload(
    clean_env, capsys, cloud, upload
):
    code, out = _bucket_preflight(clean_env, capsys, ATC_BACKUP_UPLOAD=upload)
    assert code == 0, out.err
    assert cloud["requests"] == []


@pytest.mark.parametrize("upload", ["gsc", "GCS", "s3"])
def test_settings_preflight_refuses_an_unsupported_backup_upload(
    clean_env, capsys, cloud, upload
):
    # SC-004: backup.sh refuses an unknown mode in `backup once` after
    # `stop atc`; the preflight fails first, naming only the variable.
    code, out = _bucket_preflight(
        clean_env, capsys, ATC_BACKUP_UPLOAD=upload, ATC_BACKUP_BUCKET="gs://b1"
    )
    assert code == 1
    assert out.err == "settings preflight failed (SettingError): ATC_BACKUP_UPLOAD\n"
    assert cloud["requests"] == []


def test_settings_preflight_refuses_an_unreachable_database_login(clean_env):
    # SC-004: compose builds ATC_DATABASE_URL from ATC_DB_USER; a login the
    # database refuses fails the preflight, naming variables, not the role.
    preflight = _preflight_runner(clean_env)
    result = preflight(
        ATC_DATABASE_URL="postgresql://ghost-role:pw@127.0.0.1:1/atc?connect_timeout=1"
    )
    assert result.returncode == 1
    assert result.stderr == (
        "settings preflight failed (SettingError): "
        "ATC_DATABASE_URL, ATC_DB_NAME, ATC_DB_PASSWORD, ATC_DB_USER\n"
    )
    assert "ghost-role" not in result.stdout + result.stderr


@requires_db
def test_settings_preflight_refuses_a_database_role_that_does_not_exist(clean_env):
    # SC-004: a nonexistent ATC_DB_USER against the running database fails
    # here, before release.sh stops the API, rather than at backup/migrate.
    preflight = _preflight_runner(clean_env)
    assert preflight(ATC_DATABASE_URL=TEST_DATABASE_URL).returncode == 0
    ghost = make_conninfo(TEST_DATABASE_URL, user="atc_no_such_role")
    result = preflight(ATC_DATABASE_URL=ghost)
    assert result.returncode == 1
    assert "ATC_DB_USER" in result.stderr
    assert "atc_no_such_role" not in result.stdout + result.stderr


def test_settings_preflight_names_variables_never_values(clean_env):
    # FR-012: the release journal gets the variable, not the login or value
    # a settings message quotes, and no traceback.
    preflight = _preflight_runner(clean_env)
    for name, bad, secret in (
        ("ATC_SIGNUP_ALLOWLIST", "octocat, private-login!", "private-login"),
        # A quoted entry shaped like a variable name is still a value: the
        # names come from the error's metadata, never from its message.
        ("ATC_SIGNUP_ALLOWLIST", "ATC_PRIVATE_LOGIN!", "PRIVATE_LOGIN"),
        ("ATC_EVENT_RETENTION_DAYS", "s3cret-days", "s3cret"),
        ("ATC_EVENT_RETENTION_DAYS", "ATC_SECRET_DAYS", "SECRET_DAYS"),
    ):
        result = preflight(**{name: bad})
        assert result.returncode == 1
        assert result.stderr == f"settings preflight failed (SettingError): {name}\n"
        assert secret not in result.stdout + result.stderr
    result = preflight(ATC_SIGNUP_ALLOWLIST="octocat")
    assert result.returncode == 0
    assert "octocat" not in result.stdout + result.stderr


def test_documentation_describes_the_configuration_sources():
    # US2-S7 / FR-008: CI.md, RUNBOOK.md, AGENTS.md and .env.example.
    root = SCRIPT.parents[1]
    ci = (root / "deploy" / "CI.md").read_text()
    section = ci.split("## Configuration and secrets (C46)", 1)[1].split("\n## ", 1)[0]
    flat = " ".join(section.split())
    for secret_id in (
        "atc-db-password",
        "atc-session-secret",
        "atc-webhook-secret",
        "atc-client-secret",
        "atc-coder-webhook-secret",
        "atc-reviewer-webhook-secret",
        "atc-private-key",
        "atc-coder-private-key",
        "atc-reviewer-private-key",
    ):
        assert f"`{secret_id}`" in flat
    assert "GitHub Actions variables" in flat and "Secret Manager" in flat
    assert "refuses" in flat and "release-managed name" in flat
    assert "Applying a change" in flat
    assert "gh workflow run ci.yml -R autop-dev/atc --ref main" in flat

    runbook = (root / "deploy" / "RUNBOOK.md").read_text()
    migration = runbook.split("## Configuration and secrets (C46)", 1)[1]
    migration = migration.split("\n## ", 1)[0]
    assert ".env.pre-c46" in migration
    for step in ("One-time move", "**Rotation**", "**Rollback**"):
        assert step in migration
    allowlist = runbook.split("## Signup allowlist and waitlist", 1)[1]
    allowlist = allowlist.split("\n## ", 1)[0]
    assert "gh variable set ATC_SIGNUP_ALLOWLIST" in allowlist
    assert "gh workflow run ci.yml" in allowlist
    assert "settings: Settings(… signup=allowlist …)" in allowlist

    agents = " ".join((root / "AGENTS.md").read_text().split())
    assert "`ATC_*` Actions variables" in agents
    assert "`deploy/render_env.py` (C46)" in agents
    example = (root / "deploy" / ".env.example").read_text()
    assert "Production does not use this file (C46" in example


def test_runbook_returns_to_the_atc_checkout_before_archiving():
    runbook = (SCRIPT.parents[1] / "deploy" / "RUNBOOK.md").read_text()
    assert "export ATC_CHECKOUT=/absolute/path/to/atc" in runbook
    archive = runbook.split("## 7. Code and secrets onto the VM", 1)[1]
    archive = archive.split("On the VM", 1)[0]
    assert 'cd "$ATC_CHECKOUT" && export REL=$(git rev-parse --short HEAD)' in archive
