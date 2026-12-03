#!/usr/bin/env python3
"""Render the VM's runtime env and App keys for one release (C46, CI.md).

Run by `release.sh` as root on the VM with the system python3 (stdlib only:
the VM has no venv). Two sources, never mixed:

* **Secrets** come from Google Secret Manager, read with the VM's own service
  account through the metadata server. They never pass through GitHub, the
  release archive, argv or a log line; only secret *ids* are named on failure.
* **Non-secret configuration** comes from the repository's GitHub Actions
  variables (`ATC_*` only), which CI serialises to a JSON object and uploads
  next to the archive. A variable that names a secret or a VM-managed path is
  refused, so a secret can never be "configured" into GitHub by mistake.

Everything is fetched and validated before anything is written, so a failed
fetch leaves the running release's files untouched. Every file is staged first,
then swapped in; if a later swap fails the earlier ones are put back, so the
previous files survive any failure byte for byte. The env file keeps its owner
and stays 0600, the keys are 0400 and owned by the container user (uid 10001)
as RUNBOOK §7 set them up. Values are single-quoted: Compose treats
single-quoted dotenv values literally, so a `$` in a webhook secret is never
interpolated. Compose cannot read a single-quoted value that ends in a
backslash (`\\'` is an escaped quote), so such a value is refused by name.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import random
import re
import sys
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path

# Env variable -> Secret Manager secret id (latest version is read).
SECRETS = {
    "ATC_DB_PASSWORD": "atc-db-password",
    "ATC_SESSION_SECRET": "atc-session-secret",
    "ATC_WEBHOOK_SECRET": "atc-webhook-secret",
    "ATC_CLIENT_SECRET": "atc-client-secret",
    "ATC_CODER_WEBHOOK_SECRET": "atc-coder-webhook-secret",
    "ATC_REVIEWER_WEBHOOK_SECRET": "atc-reviewer-webhook-secret",
}
# Key file under shared/keys -> secret id. Mounted read-only at /srv/atc/keys.
KEY_FILES = {
    "atc.pem": "atc-private-key",
    "coder.pem": "atc-coder-private-key",
    "reviewer.pem": "atc-reviewer-private-key",
}
# Must be configured in GitHub; the plane or Compose cannot start without them.
REQUIRED = (
    "ATC_API_HOST",
    "ATC_PUBLIC_URL",
    "ATC_WEB_ORIGIN",
    "ATC_APP_ID",
    "ATC_CLIENT_ID",
    "ATC_CODER_APP_ID",
    "ATC_CODER_BOT_USER_ID",
    "ATC_REVIEWER_APP_ID",
    "ATC_BACKUP_BUCKET",
    "ATC_BACKUP_AGE_RECIPIENT",
)
# Set by this script, compose or release.sh; a GitHub variable may not override
# them (a wrong key path or env file would only fail after the migration).
MANAGED = frozenset(
    {
        "ATC_ENV_FILE",
        "ATC_KEYS_DIR",
        "ATC_PRIVATE_KEY_PATH",
        "ATC_CODER_PRIVATE_KEY_PATH",
        "ATC_REVIEWER_PRIVATE_KEY_PATH",
        "ATC_DATABASE_URL",
        "ATC_DB_PASSWORD_URL",
        "ATC_TAG",
        "ATC_BUILD",
    }
)
# Compose's local-rehearsal overrides (rehearse.sh): production publishes 80 and
# 443, the ports ACME and release.sh's readiness check use. Caddy is recreated
# only after the old API stopped, so a moved port must fail here.
REHEARSAL = frozenset({"ATC_HTTP_PORT", "ATC_HTTPS_PORT"})
KEYS_OWNER = (10001, 10001)  # the container user (Dockerfile `USER atc`)
_NAME = re.compile(r"ATC_[A-Z0-9_]+")  # fullmatch: `$` admits a final "\n"
_METADATA = "http://metadata.google.internal/computeMetadata/v1"
# One PEM block, nothing around it: BEGIN and END labels match, base64 between.
# RSA only (PKCS#1 or PKCS#8): the Apps sign their JWTs with RS256.
_PEM = re.compile(
    rb"-----BEGIN ((?:RSA )?PRIVATE KEY)-----\r?\n"
    rb"([A-Za-z0-9+/=\r\n]+)"
    rb"-----END \1-----"
)
_RSA_OID = bytes.fromhex("2a864886f70d010101")  # rsaEncryption
_RSA_ALGORITHMS = ([(0x06, _RSA_OID), (0x05, b"")], [(0x06, _RSA_OID)])


class RenderError(Exception):
    """A refusal that names variables or secret ids, never values."""


def validate_config(config: object) -> dict[str, str]:
    if not isinstance(config, dict):
        raise RenderError("configuration must be a JSON object of ATC_* variables")
    bad = sorted(
        str(k) for k in config if not isinstance(k, str) or not _NAME.fullmatch(k)
    )
    if bad:
        raise RenderError(f"not ATC_* variable names: {', '.join(bad)}")
    secret = sorted(k for k in config if k in SECRETS)
    if secret:
        raise RenderError(
            f"secrets belong in Secret Manager, not GitHub variables: {', '.join(secret)}"
        )
    managed = sorted(k for k in config if k in MANAGED)
    if managed:
        raise RenderError(
            f"managed by the release, remove from GitHub: {', '.join(managed)}"
        )
    rehearsal = sorted(k for k in config if k in REHEARSAL)
    if rehearsal:
        raise RenderError(
            "rehearsal-only, production publishes 80 and 443; remove from"
            f" GitHub: {', '.join(rehearsal)}"
        )
    missing = [k for k in REQUIRED if not config.get(k)]
    if missing:
        raise RenderError(f"missing GitHub variables: {', '.join(missing)}")
    for name, value in config.items():
        _check_value(name, value)
    return dict(config)


def _check_value(name: str, value: object) -> None:
    if not isinstance(value, str):
        raise RenderError(f"{name}: value must be a string")
    if "'" in value or "\n" in value or "\r" in value or "\0" in value:
        raise RenderError(f"{name}: value contains a quote, newline or NUL")
    # Compose's dotenv parser reads `\'` as an escaped quote, so a single-quoted
    # value cannot end in a backslash: the line would fail to parse or swallow
    # the next one (FR-005 keeps `NAME='value'`). Any other backslash stays
    # literal.
    if value.endswith("\\"):
        raise RenderError(f"{name}: value ends with a backslash")


def _fetch(fetch: Callable[[str], bytes], secret_id: str) -> bytes:
    # Every fetch failure names the secret id and the exception type only:
    # its message may quote a payload.
    try:
        return fetch(secret_id)
    except Exception as exc:  # noqa: BLE001 — any fetch failure, named by id
        raise RenderError(
            f"cannot read secret {secret_id}: {type(exc).__name__}"
        ) from None


def render(
    config: Mapping[str, str],
    shared: Path,
    fetch: Callable[[str], bytes],
    *,
    keys_owner: tuple[int, int] = KEYS_OWNER,
) -> None:
    config = validate_config(config)
    # Fetch everything first: a partial render must never reach the disk.
    secrets = {}
    for name, secret_id in SECRETS.items():
        # Created with `echo … | gcloud secrets create --data-file=-`, a scalar
        # secret often carries a trailing newline that would break HMAC checks.
        try:
            value = _fetch(fetch, secret_id).decode().rstrip("\r\n")
        except UnicodeDecodeError:
            # The codec error quotes the offending byte; name the id only.
            raise RenderError(f"secret {secret_id} is not UTF-8") from None
        if not value:
            raise RenderError(f"secret {secret_id} is empty")
        _check_value(f"secret {secret_id}", value)
        secrets[name] = value
    keys = {}
    for filename, secret_id in KEY_FILES.items():
        pem = _fetch(fetch, secret_id)
        if not _is_pem_key(pem):
            raise RenderError(f"secret {secret_id} is not a PEM private key")
        keys[filename] = pem

    keys_dir = shared / "keys"
    managed = {
        "ATC_ENV_FILE": str(shared / ".env"),
        "ATC_KEYS_DIR": str(keys_dir),
        "ATC_PRIVATE_KEY_PATH": "/srv/atc/keys/atc.pem",
        "ATC_CODER_PRIVATE_KEY_PATH": "/srv/atc/keys/coder.pem",
        "ATC_REVIEWER_PRIVATE_KEY_PATH": "/srv/atc/keys/reviewer.pem",
        # Compose builds ATC_DATABASE_URL from this: a raw `/`, `@`, `:` or `%`
        # in the password would split the URL and fail only after the old API
        # stopped. POSTGRES_PASSWORD and PGPASSWORD keep the raw value.
        "ATC_DB_PASSWORD_URL": urllib.parse.quote(secrets["ATC_DB_PASSWORD"], safe=""),
    }
    lines = [
        "# Rendered by deploy/render_env.py on every release; edits here are lost.",
        "# Change GitHub variables or Secret Manager versions, then redeploy.",
    ]
    for name, value in sorted({**config, **managed, **secrets}.items()):
        lines.append(f"{name}='{value}'")

    env_path = shared / ".env"
    try:
        stat = env_path.stat()
        owner = (stat.st_uid, stat.st_gid)
    except FileNotFoundError:
        owner = (os.getuid(), os.getgid())
    files = [(keys_dir / name, pem, 0o400, *keys_owner) for name, pem in keys.items()]
    files.append((env_path, ("\n".join(lines) + "\n").encode(), 0o600, *owner))

    keys_dir.mkdir(mode=0o700, exist_ok=True)
    os.chown(keys_dir, *keys_owner)
    # Writable only while replacing; 0500 again for the container user after,
    # inside the commit so a failed chmod puts the previous files back.
    os.chmod(keys_dir, 0o700)
    try:
        _commit(files, shared, finalize=lambda: os.chmod(keys_dir, 0o500))
    except BaseException:
        with contextlib.suppress(OSError):
            os.chmod(keys_dir, 0o500)
        raise


def _is_pem_key(pem: bytes) -> bool:
    match = _PEM.fullmatch(pem.strip())
    if not match:
        return False
    try:
        der = base64.b64decode(re.sub(rb"\s", b"", match[2]), validate=True)
        if match[1] == b"PRIVATE KEY":
            # PKCS#8: version, rsaEncryption AlgorithmIdentifier (NULL
            # parameters), PKCS#1 key, and nothing after them.
            fields = _sequence(der)
            if len(fields) != 3:
                return False
            version, (algorithm_tag, algorithm), (key_tag, key) = fields
            if (
                version != (0x02, b"\x00")
                or algorithm_tag != 0x30
                or _elements(algorithm) not in _RSA_ALGORITHMS
                or key_tag != 0x04
            ):
                return False
            der = key
        return _is_rsa_key(der)
    except ValueError:  # binascii.Error included
        return False


def _is_rsa_key(der: bytes) -> bool:
    """A PKCS#1 RSAPrivateKey of at least 2048 bits (GitHub's App key size)
    whose numbers agree (n = pq for distinct primes, an odd e below n, d below
    n, e·d = 1 mod p-1 and q-1, the CRT parts, qinv below p), so a truncated,
    corrupted, made-up or toy key is refused here and not after the old API
    stopped. Each INTEGER is minimal DER: the loader refuses an empty or
    zero-padded one that would otherwise read as a valid number."""
    fields = _sequence(der)
    if len(fields) != 9 or any(
        tag != 0x02 or not _is_der_integer(body) for tag, body in fields
    ):
        return False
    version, n, e, d, p, q, dp, dq, qinv = (
        int.from_bytes(body, "big", signed=True) for _, body in fields
    )
    return (
        version == 0
        and n.bit_length() >= _RSA_MIN_BITS
        and 2 < e < n
        and e % 2 == 1
        and 2 < d < n
        and min(p, q) > 2
        and p != q
        and n == p * q
        and e * d % (p - 1) == 1
        and e * d % (q - 1) == 1
        and dp == d % (p - 1)
        and dq == d % (q - 1)
        and 0 < qinv < p
        and qinv * q % p == 1
        and _is_probable_prime(p)
        and _is_probable_prime(q)
    )


def _is_der_integer(body: bytes) -> bool:
    """Non-empty, without a leading byte that only repeats the sign bit."""
    if not body:
        return False
    return len(body) == 1 or (body[0], body[1] >> 7) not in ((0x00, 0), (0xFF, 1))


_RSA_MIN_BITS = 2048
_SMALL_PRIMES = (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47)


def _is_probable_prime(n: int) -> bool:
    """Miller-Rabin over the small primes and random bases: e·d = 1 mod p-1
    also holds for composite factors (p = 9, q = 25, e = d = 5)."""
    if n in _SMALL_PRIMES:
        return True
    if n < 2 or any(n % s == 0 for s in _SMALL_PRIMES):
        return False
    r, m = 0, n - 1
    while m % 2 == 0:
        r, m = r + 1, m // 2
    rng = random.SystemRandom()
    bases = [*_SMALL_PRIMES, *(rng.randrange(2, n - 1) for _ in range(16))]
    for a in bases:
        x = pow(a, m, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = x * x % n
            if x == n - 1:
                break
        else:
            return False
    return True


def _sequence(der: bytes) -> list[tuple[int, bytes]]:
    """The elements of the one DER SEQUENCE that is all of `der`."""
    tag, body, end = _element(der, 0)
    if tag != 0x30 or end != len(der):
        raise ValueError("not one DER sequence")
    return _elements(body)


def _elements(der: bytes) -> list[tuple[int, bytes]]:
    elements, pos = [], 0
    while pos < len(der):
        tag, body, pos = _element(der, pos)
        elements.append((tag, body))
    return elements


def _element(der: bytes, pos: int) -> tuple[int, bytes, int]:
    """(tag, contents, end) of the DER element at `pos`; ValueError if cut."""
    if pos + 2 > len(der):
        raise ValueError("truncated DER")
    tag, length = der[pos], der[pos + 1]
    pos += 2
    if length & 0x80:
        size = length & 0x7F
        if not 1 <= size <= 4 or pos + size > len(der):
            raise ValueError("bad DER length")
        length = int.from_bytes(der[pos : pos + size], "big")
        pos += size
    if pos + length > len(der):
        raise ValueError("truncated DER")
    return tag, der[pos : pos + length], pos + length


def _commit(
    files: list[tuple[Path, bytes, int, int, int]],
    backups: Path,
    finalize: Callable[[], None],
) -> None:
    """Replace every file or none: stage all, then swap each in behind a hard
    link (in `backups`, which `finalize` leaves writable) to its previous
    inode, which a failed later swap or a failed `finalize` moves back.
    Dropping those links is the commit's last step and cannot fail it: a stale
    link is harmless and the next render replaces it."""
    staged: list[tuple[Path, str]] = []
    swapped: list[tuple[Path, Path | None]] = []
    try:
        for path, data, mode, uid, gid in files:
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
            staged.append((path, tmp))
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.chmod(tmp, mode)
            os.chown(tmp, uid, gid)
        for path, tmp in staged:
            previous = None
            if path.exists():
                previous = backups / f".{path.name}~previous"
                previous.unlink(missing_ok=True)
                os.link(path, previous)
            swapped.append((path, previous))
            os.replace(tmp, path)
        finalize()
    except BaseException:
        for path, previous in reversed(swapped):
            if previous is not None:
                os.replace(previous, path)
                # A no-op when `path` was never swapped (same inode): drop it.
                previous.unlink(missing_ok=True)
            else:
                path.unlink(missing_ok=True)
        for _, tmp in staged:
            Path(tmp).unlink(missing_ok=True)
        raise
    for _, previous in swapped:
        if previous is not None:
            with contextlib.suppress(OSError):
                previous.unlink()


def secret_manager_fetch() -> Callable[[str], bytes]:
    """Read secrets as the VM's service account (needs secretAccessor per secret
    and the VM's cloud-platform scope, RUNBOOK §5)."""

    def get(url: str, headers: dict[str, str]) -> bytes:
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.read()

    meta = {"Metadata-Flavor": "Google"}
    try:
        project = get(f"{_METADATA}/project/project-id", meta).decode()
        token = json.loads(
            get(f"{_METADATA}/instance/service-accounts/default/token", meta)
        )["access_token"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RenderError(
            f"cannot read the VM token from the metadata server: {type(exc).__name__}"
        ) from None
    auth = {"Authorization": f"Bearer {token}"}

    def fetch(secret_id: str) -> bytes:
        url = (
            "https://secretmanager.googleapis.com/v1/projects/"
            f"{project}/secrets/{secret_id}/versions/latest:access"
        )
        # render() names the secret id and the exception type of a failure.
        return base64.b64decode(json.loads(get(url, auth))["payload"]["data"])

    return fetch


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--config", type=Path, required=True, help="CI's ATC_* variables JSON"
    )
    parser.add_argument("--shared", type=Path, required=True, help="/srv/atc/shared")
    args = parser.parse_args(argv)
    try:
        # Validate before the metadata server is asked for a token, so a bad
        # configuration is named even when the token cannot be read.
        config = validate_config(json.loads(args.config.read_text()))
        render(config, args.shared, secret_manager_fetch())
    except (RenderError, json.JSONDecodeError, OSError) as exc:
        print(f"render_env: {exc}", file=sys.stderr)
        return 1
    counts = f"{len(config)} variables, {len(SECRETS)} secrets, {len(KEY_FILES)} keys"
    print(f"render_env: wrote {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
