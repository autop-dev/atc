"""deploy/render_env.py: secrets from Secret Manager, config from GitHub, never mixed."""

import base64
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import urllib.parse
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

_PATH = Path(__file__).resolve().parents[1] / "deploy" / "render_env.py"
_spec = importlib.util.spec_from_file_location("render_env", _PATH)
render_env = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(render_env)


def _key_pem(key, form=serialization.PrivateFormat.TraditionalOpenSSL):
    return key.private_bytes(
        serialization.Encoding.PEM, form, serialization.NoEncryption()
    )


def _rsa_pem(form=serialization.PrivateFormat.TraditionalOpenSSL, bits=2048):
    return _key_pem(
        rsa.generate_private_key(public_exponent=65537, key_size=bits), form
    )


def _rewrap(pem, edit):
    # The same PEM labels around an edited DER body.
    lines = pem.strip().splitlines()
    der = edit(base64.b64decode(b"".join(lines[1:-1])))
    return b"\n".join([lines[0], base64.encodebytes(der).strip(), lines[-1]]) + b"\n"


def _flip(der, at):
    return der[:at] + bytes([der[at] ^ 1]) + der[at + 1 :]


def _with_field(der, field):
    # The outer DER SEQUENCE with `field` appended, its length re-encoded.
    _, body, _ = render_env._element(der, 0)
    body += field
    size = len(body).to_bytes((len(body).bit_length() + 7) // 8, "big")
    return b"\x30" + bytes([0x80 | len(size)]) + size + body


def _pkcs1_pem(*numbers):
    # A PKCS#1 RSAPrivateKey of small non-negative numbers (short-form DER).
    body = b"".join(
        b"\x02" + bytes([len(raw)]) + raw
        for raw in (n.to_bytes(n.bit_length() // 8 + 1, "big") for n in numbers)
    )
    der = b"\x30" + bytes([len(body)]) + body
    return (
        b"-----BEGIN RSA PRIVATE KEY-----\n"
        + base64.encodebytes(der)
        + b"-----END RSA PRIVATE KEY-----\n"
    )


def _tlv(tag, body):
    # One DER element, its length in short or long form.
    if len(body) < 0x80:
        return bytes([tag, len(body)]) + body
    size = len(body).to_bytes((len(body).bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(size)]) + size + body


def _int(n):
    return n.to_bytes(n.bit_length() // 8 + 1, "big")


_NUMBERS = rsa.generate_private_key(
    public_exponent=65537, key_size=2048
).private_numbers()
# The INTEGER bodies of a real 2048-bit PKCS#1 key, in field order.
_FIELDS = [
    _int(n)
    for n in (
        0,
        _NUMBERS.public_numbers.n,
        _NUMBERS.public_numbers.e,
        _NUMBERS.d,
        _NUMBERS.p,
        _NUMBERS.q,
        _NUMBERS.dmp1,
        _NUMBERS.dmq1,
        _NUMBERS.iqmp,
    )
]


def _fields_pem(fields):
    der = _tlv(0x30, b"".join(_tlv(0x02, body) for body in fields))
    return (
        b"-----BEGIN RSA PRIVATE KEY-----\n"
        + base64.encodebytes(der)
        + b"-----END RSA PRIVATE KEY-----\n"
    )


# Real numbers the runtime loader refuses (FR-004): an empty or zero-padded
# version INTEGER, and a CRT coefficient past p that still meets qinv·q = 1
# mod p.
LOADER_REFUSED = [
    _fields_pem([b"", *_FIELDS[1:]]),
    _fields_pem([b"\x00\x00", *_FIELDS[1:]]),
    _fields_pem([*_FIELDS[:8], _int(_NUMBERS.iqmp + _NUMBERS.p)]),
]

PEM = _rsa_pem()
NEW_PEM = _rsa_pem()
PKCS8_PEM = _rsa_pem(serialization.PrivateFormat.PKCS8)
CONFIG = {name: f"value-{name.lower()}" for name in render_env.REQUIRED}
OWNER = (os.getuid(), os.getgid())


def secret_store(**overrides):
    store = {sid: f"s3cr$t-{sid}\n".encode() for sid in render_env.SECRETS.values()}
    store.update(dict.fromkeys(render_env.KEY_FILES.values(), PEM))
    store.update(overrides)
    calls = []

    def fetch(secret_id):
        calls.append(secret_id)
        value = store[secret_id]
        if isinstance(value, Exception):
            raise value
        return value

    return fetch, calls


def render(tmp_path, config=None, **secrets):
    fetch, calls = secret_store(**secrets)
    render_env.render(config or CONFIG, tmp_path, fetch, keys_owner=OWNER)
    return calls


def env_lines(tmp_path):
    return (tmp_path / ".env").read_text().splitlines()


def test_renders_config_secrets_and_managed_paths(tmp_path):
    config = {**CONFIG, "ATC_SIGNUP_ALLOWLIST": "example-user, alice"}
    render(tmp_path, config)
    lines = env_lines(tmp_path)
    assert "ATC_SIGNUP_ALLOWLIST='example-user, alice'" in lines
    assert "ATC_API_HOST='value-atc_api_host'" in lines
    # Trailing newline stripped; `$` kept literal by single quotes.
    assert "ATC_SESSION_SECRET='s3cr$t-atc-session-secret'" in lines
    assert f"ATC_KEYS_DIR='{tmp_path / 'keys'}'" in lines
    assert "ATC_CODER_PRIVATE_KEY_PATH='/srv/atc/keys/coder.pem'" in lines
    assert stat.S_IMODE((tmp_path / ".env").stat().st_mode) == 0o600
    for name in render_env.KEY_FILES:
        key = tmp_path / "keys" / name
        assert key.read_bytes() == PEM
        assert stat.S_IMODE(key.stat().st_mode) == 0o400
    assert stat.S_IMODE((tmp_path / "keys").stat().st_mode) == 0o500


def test_accepts_a_pkcs8_rsa_key(tmp_path):
    render(tmp_path, **{"atc-coder-private-key": PKCS8_PEM})
    assert (tmp_path / "keys" / "coder.pem").read_bytes() == PKCS8_PEM


def test_rebuilt_key_fields_load_and_their_malformed_variants_do_not(tmp_path):
    # The refusal cases above differ from a loadable key only where intended.
    pem = _fields_pem(_FIELDS)
    serialization.load_pem_private_key(pem, None)
    render(tmp_path, **{"atc-private-key": pem})
    assert (tmp_path / "keys" / "atc.pem").read_bytes() == pem
    for bad in LOADER_REFUSED:
        with pytest.raises(ValueError):
            serialization.load_pem_private_key(bad, None)


def test_db_password_rotation_is_url_encoded_for_compose(tmp_path):
    # SC-004: a rotated password with URL-reserved characters must not split
    # the ATC_DATABASE_URL Compose builds after the old API stopped.
    password = "p/w@x:y%z?#"
    render(tmp_path, **{"atc-db-password": f"{password}\n".encode()})
    lines = env_lines(tmp_path)
    assert f"ATC_DB_PASSWORD='{password}'" in lines
    (encoded,) = [
        line.split("=", 1)[1].strip("'")
        for line in lines
        if line.startswith("ATC_DB_PASSWORD_URL=")
    ]
    url = urllib.parse.urlsplit(f"postgresql://atc:{encoded}@postgres:5432/atc")
    assert (url.hostname, url.port, url.path) == ("postgres", 5432, "/atc")
    assert urllib.parse.unquote(url.password) == password


def test_compose_builds_database_urls_from_the_encoded_password():
    compose = (_PATH.parent / "compose.yml").read_text()
    urls = [line for line in compose.splitlines() if "ATC_DATABASE_URL:" in line]
    assert len(urls) == 2
    for line in urls:
        assert ":${ATC_DB_PASSWORD_URL:-${ATC_DB_PASSWORD}}@postgres:" in line


def _compose_available():
    if not shutil.which("docker"):
        return False
    probe = subprocess.run(
        ["docker", "compose", "version"], capture_output=True, check=False
    )
    return probe.returncode == 0


@pytest.mark.skipif(not _compose_available(), reason="needs docker compose")
def test_compose_reads_every_rendered_value_back_unchanged(tmp_path):
    # FR-005: Compose parses the rendered `.env` both for interpolation
    # (--env-file) and as the atc service's env_file; every permitted value,
    # backslashes, `$`, `#`, `"`, `%` and spaces included, must reach both
    # exactly as configured.
    config = {
        **CONFIG,
        "ATC_SIGNUP_ALLOWLIST": 'a\\b \\n $HOME ${X} #c "d" %e',
    }
    secrets = {
        "atc-db-password": b'p\\w$x#y "z"%@/:\n',
        "atc-session-secret": b"\\$s\\\\e\\c",
    }
    render(tmp_path, config, **secrets)
    expected = {
        **config,
        "ATC_DB_PASSWORD": 'p\\w$x#y "z"%@/:',
        "ATC_SESSION_SECRET": "\\$s\\\\e\\c",
    }
    (tmp_path / "compose.yml").write_text(
        "services:\n  atc:\n    image: busybox\n    env_file: ./.env\n"
    )
    compose = ["docker", "compose", "--project-directory", str(tmp_path)]
    compose += ["-f", str(tmp_path / "compose.yml"), "--env-file"]
    compose += [str(tmp_path / ".env"), "config"]
    interpolation = subprocess.run(
        [*compose, "--environment"], capture_output=True, text=True
    )
    assert interpolation.returncode == 0, interpolation.stderr
    seen = dict(line.split("=", 1) for line in interpolation.stdout.splitlines())
    assert {name: seen.get(name) for name in expected} == expected
    project = subprocess.run(
        [*compose, "--format", "json"], capture_output=True, text=True
    )
    assert project.returncode == 0, project.stderr
    container = json.loads(project.stdout)["services"]["atc"]["environment"]
    # `config` prints a literal `$` as `$$`.
    assert {
        name: container.get(name, "").replace("$$", "$") for name in expected
    } == expected


def test_rerender_replaces_previous_values(tmp_path):
    render(tmp_path, {**CONFIG, "ATC_SIGNUP_ALLOWLIST": "example-user"})
    render(tmp_path, CONFIG)
    assert not any(
        line.startswith("ATC_SIGNUP_ALLOWLIST") for line in env_lines(tmp_path)
    )


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({**CONFIG, "ATC_SESSION_SECRET": "x"}, "Secret Manager"),
        ({**CONFIG, "ATC_KEYS_DIR": "/tmp"}, "managed by the release"),
        ({**CONFIG, "ATC_DB_PASSWORD_URL": "x"}, "managed by the release"),
        # SC-004: rehearsal-only Compose ports; production publishes 80 and 443.
        ({**CONFIG, "ATC_HTTPS_PORT": "8443"}, "rehearsal-only.*ATC_HTTPS_PORT"),
        ({**CONFIG, "ATC_HTTP_PORT": "8080"}, "rehearsal-only.*ATC_HTTP_PORT"),
        ({**CONFIG, "GH_TOKEN": "x"}, "not ATC_"),
        ({**CONFIG, "atc_lower": "x"}, "not ATC_"),
        # `$` would match before a final newline; the whole name must match.
        ({**CONFIG, "ATC_APP_SLUG\n": "x"}, "not ATC_"),
        ({k: v for k, v in CONFIG.items() if k != "ATC_PUBLIC_URL"}, "ATC_PUBLIC_URL"),
        ({**CONFIG, "ATC_APP_SLUG": "a'b"}, "ATC_APP_SLUG"),
        ({**CONFIG, "ATC_APP_SLUG": "a\nATC_X=y"}, "ATC_APP_SLUG"),
        # Compose would read `\'` as an escaped closing quote (FR-005).
        ({**CONFIG, "ATC_SIGNUP_ALLOWLIST": "alice\\"}, "ATC_SIGNUP_ALLOWLIST"),
        ({**CONFIG, "ATC_WEB_CONCURRENCY": 2}, "ATC_WEB_CONCURRENCY"),
        (["ATC_API_HOST"], "JSON object"),
    ],
)
def test_refuses_bad_config_before_reading_secrets(tmp_path, config, message):
    fetch, calls = secret_store()
    with pytest.raises(render_env.RenderError, match=message):
        render_env.render(config, tmp_path, fetch, keys_owner=OWNER)
    assert calls == []
    assert not (tmp_path / ".env").exists()


@pytest.mark.parametrize(
    ("secret", "value", "message"),
    [
        (
            "atc-reviewer-private-key",
            OSError("connection reset reading s3cr"),
            "cannot read secret atc-reviewer-private-key: OSError",
        ),
        ("atc-private-key", b"not a key", "not a PEM"),
        ("atc-private-key", b"junk PRIVATE KEY-----", "not a PEM"),
        ("atc-coder-private-key", PEM.split(b"-----END")[0], "not a PEM"),
        ("atc-coder-private-key", PEM.replace(b"END RSA", b"END EC"), "not a PEM"),
        ("atc-private-key", PEM.replace(b"MII", b"M!I", 1), "not a PEM"),
        # FR-004: the key material itself is checked, not just its armour.
        (
            "atc-private-key",
            b"-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIBAAJB\n"
            b"-----END RSA PRIVATE KEY-----\n",
            "not a PEM",
        ),
        ("atc-private-key", _rewrap(PEM, lambda der: der[:-40]), "not a PEM"),
        # Composite factors satisfy every congruence: p=9, q=25, n=225, e=d=5,
        # dp=5, dq=5, qinv=4. Runtime loading would refuse it after the stop.
        ("atc-private-key", _pkcs1_pem(0, 225, 5, 5, 9, 25, 5, 5, 4), "not a PEM"),
        # Consistent but unusable for RS256: p=7, q=11, n=77, e=7, d=43, and a
        # real key below GitHub's 2048 bits.
        ("atc-private-key", _pkcs1_pem(0, 77, 7, 43, 7, 11, 1, 3, 2), "not a PEM"),
        ("atc-coder-private-key", _rsa_pem(bits=1024), "not a PEM"),
        *(("atc-private-key", pem, "not a PEM") for pem in LOADER_REFUSED),
        ("atc-private-key", _rewrap(PEM, lambda der: _flip(der, 40)), "not a PEM"),
        (
            "atc-coder-private-key",
            _rewrap(PKCS8_PEM, lambda der: _flip(der, 80)),
            "not a PEM",
        ),
        # A valid PKCS#8 structure followed by an extra INTEGER.
        (
            "atc-coder-private-key",
            _rewrap(PKCS8_PEM, lambda der: _with_field(der, b"\x02\x01\x00")),
            "not a PEM",
        ),
        (
            "atc-reviewer-private-key",
            _key_pem(ec.generate_private_key(ec.SECP256R1())),
            "not a PEM",
        ),
        (
            "atc-reviewer-private-key",
            _key_pem(
                ec.generate_private_key(ec.SECP256R1()),
                serialization.PrivateFormat.PKCS8,
            ),
            "not a PEM",
        ),
        ("atc-db-password", b"\n", "empty"),
        ("atc-webhook-secret", b"it's", "quote"),
        ("atc-db-password", b"pw\\\n", "atc-db-password: value ends with a backslash"),
        ("atc-client-secret", b"s3cr\xff", "atc-client-secret is not UTF-8"),
    ],
    # Generated keys differ per xdist worker; ids must not carry them.
    ids=lambda value: value if isinstance(value, str) else type(value).__name__,
)
def test_secret_failure_leaves_previous_files_untouched(
    tmp_path, secret, value, message
):
    render(tmp_path)
    files = [tmp_path / ".env", *(tmp_path / "keys").iterdir()]
    before = [f.read_bytes() for f in files]
    with pytest.raises(render_env.RenderError, match=message) as exc:
        render(tmp_path, {**CONFIG, "ATC_SIGNUP_ALLOWLIST": "x"}, **{secret: value})
    assert [f.read_bytes() for f in files] == before
    # Refusals name the secret id, never a secret value.
    assert secret in str(exc.value)
    assert "s3cr" not in str(exc.value)


@pytest.mark.parametrize("failing", ["reviewer.pem", ".env"])
def test_failed_swap_restores_every_previous_file(tmp_path, monkeypatch, failing):
    # FR-004: a failure replacing a later file must not leave earlier ones new.
    render(tmp_path)
    files = [tmp_path / ".env", *(tmp_path / "keys").iterdir()]
    before = {f: f.read_bytes() for f in files}
    replace = os.replace

    def flaky(src, dst):
        # Fail swapping the staged file in; the restore of `~previous` works.
        if Path(src).name.startswith(f".{failing}.") and Path(dst).name == failing:
            raise OSError("disk full")
        replace(src, dst)

    monkeypatch.setattr(render_env.os, "replace", flaky)
    with pytest.raises(OSError, match="disk full"):
        render(
            tmp_path,
            {**CONFIG, "ATC_SIGNUP_ALLOWLIST": "x"},
            **{"atc-private-key": NEW_PEM},
        )
    assert {f: f.read_bytes() for f in files} == before
    assert sorted(p.name for p in tmp_path.rglob("*") if p.is_file()) == sorted(
        f.name for f in files
    )
    assert stat.S_IMODE((tmp_path / "keys").stat().st_mode) == 0o500


def test_failed_keys_dir_chmod_restores_every_previous_file(tmp_path, monkeypatch):
    # FR-004: closing `keys/` again is part of the commit; if it fails after
    # every swap, the previous files come back and the render fails.
    render(tmp_path)
    files = [tmp_path / ".env", *(tmp_path / "keys").iterdir()]
    before = {f: f.read_bytes() for f in files}
    chmod, failed = os.chmod, []

    def flaky(path, mode):
        if Path(path) == tmp_path / "keys" and mode == 0o500 and not failed:
            failed.append(path)
            raise OSError("read-only file system")
        chmod(path, mode)

    monkeypatch.setattr(render_env.os, "chmod", flaky)
    with pytest.raises(OSError, match="read-only"):
        render(
            tmp_path,
            {**CONFIG, "ATC_SIGNUP_ALLOWLIST": "x"},
            **{"atc-private-key": NEW_PEM},
        )
    assert failed
    assert {f: f.read_bytes() for f in files} == before
    assert sorted(p.name for p in tmp_path.rglob("*") if p.is_file()) == sorted(
        f.name for f in files
    )
    assert stat.S_IMODE((tmp_path / "keys").stat().st_mode) == 0o500


def test_failed_backup_cleanup_still_commits(tmp_path, monkeypatch):
    # Past the commit a failed cleanup is not a failure: the new files are in
    # and reported as written; the stale link goes with the next render.
    render(tmp_path)
    unlink = Path.unlink

    def flaky(self, missing_ok=False):
        if self.name.endswith("~previous") and not missing_ok:
            raise OSError("busy")
        unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", flaky)
    render(
        tmp_path,
        {**CONFIG, "ATC_SIGNUP_ALLOWLIST": "x"},
        **{"atc-private-key": NEW_PEM},
    )
    assert (tmp_path / "keys" / "atc.pem").read_bytes() == NEW_PEM
    assert "ATC_SIGNUP_ALLOWLIST='x'" in env_lines(tmp_path)
    assert stat.S_IMODE((tmp_path / "keys").stat().st_mode) == 0o500
    monkeypatch.undo()
    render(tmp_path)
    assert not list(tmp_path.rglob("*~previous"))


def test_main_names_bad_config_before_reading_the_token(tmp_path, monkeypatch, capsys):
    # FR-003: the metadata token is not asked for until the config is valid.
    config = tmp_path / "config.json"
    config.write_text('{"ATC_KEYS_DIR": "/tmp"}')

    def no_token():
        raise render_env.RenderError("cannot read the VM token")

    monkeypatch.setattr(render_env, "secret_manager_fetch", no_token)
    assert render_env.main(["--config", str(config), "--shared", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "ATC_KEYS_DIR" in err
    assert "token" not in err


def test_main_reports_without_values(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.json"
    config.write_text('{"ATC_SESSION_SECRET": "hunter2"}')
    monkeypatch.setattr(render_env, "secret_manager_fetch", lambda: secret_store()[0])
    assert render_env.main(["--config", str(config), "--shared", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "ATC_SESSION_SECRET" in err
    assert "hunter2" not in err
