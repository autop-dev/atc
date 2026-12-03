"""Production entrypoint: `python -m atc.serve` (the image's CMD).

Runs uvicorn with the plane's JSON logging (`atc.logconfig.LOGGING`) instead of
uvicorn's defaults, which dropped every `atc.*` INFO line, and with the access
log off (D25: its line includes the query string; Caddy logs requests without
it). Proxy headers are trusted from any address because the only thing that
can reach port 8000 is Caddy on the Compose network — the port is never
published on the host.

`ATC_WEB_CONCURRENCY` sets the worker count (1 on the alpha e2-micro; long-poll
claims hold connections, so workers and `ATC_DB_POOL_SIZE` grow together —
deploy/README.md).
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import sys
from collections.abc import Mapping

import uvicorn

from atc.logconfig import LOGGING
from atc.settings import SettingError, Settings


def _count(
    env: Mapping[str, str], name: str, default: str, high: int | None = None
) -> int:
    try:
        value = int(env.get(name, default))
    except ValueError:
        value = 0
    if high is not None and not 1 <= value <= high:
        raise SettingError(f"{name} must be an integer from 1 to {high}", name)
    if value < 1:
        raise SettingError(f"{name} must be a positive integer", name)
    return value


_HOSTNAME = re.compile(
    r"(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
)


def _host(env: Mapping[str, str]) -> str:
    """An IP address, or a hostname that resolves here, that this host can
    bind, so a malformed or unavailable ATC_BIND_HOST fails the preflight
    rather than uvicorn's bind after the old API stopped."""
    value = env.get("ATC_BIND_HOST", "0.0.0.0")
    try:
        ipaddress.ip_address(value)
    except ValueError:
        if not _HOSTNAME.fullmatch(value):
            raise SettingError(
                "ATC_BIND_HOST must be an IP address or a resolvable hostname",
                "ATC_BIND_HOST",
            ) from None
    # uvicorn's own bind (IPv6 when the host has a colon), on an ephemeral port.
    family = socket.AF_INET6 if ":" in value else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((value, 0))
    except OSError:
        raise SettingError(
            "ATC_BIND_HOST must be an address this host can bind", "ATC_BIND_HOST"
        ) from None
    return value


def options(env: Mapping[str, str] = os.environ) -> dict[str, object]:
    """uvicorn's arguments from the environment. release.sh's settings preflight
    calls this too, so a malformed host or number fails before the old API
    stops."""
    return {
        "host": _host(env),
        "port": _count(env, "ATC_BIND_PORT", "8000", high=65535),
        "workers": _count(env, "ATC_WEB_CONCURRENCY", "1"),
    }


# Caddy proxies to `atc:8000` over the Compose network and the healthcheck asks
# `127.0.0.1:8000`, so production listens on every IPv4 interface on port 8000.
# Not `::`: one worker serves through asyncio's create_server, which sets
# IPV6_V6ONLY, so the IPv4 healthcheck would never reach it.
_PRODUCTION_HOST = "0.0.0.0"
_PRODUCTION_PORT = 8000


def _production_listen(server: Mapping[str, object]) -> None:
    if server["host"] != _PRODUCTION_HOST:
        raise SettingError(
            "ATC_BIND_HOST must be 0.0.0.0 so Caddy and the IPv4 healthcheck"
            " reach the API",
            "ATC_BIND_HOST",
        )
    if server["port"] != _PRODUCTION_PORT:
        raise SettingError(
            "ATC_BIND_PORT must be 8000, the port Caddy and the healthcheck use",
            "ATC_BIND_PORT",
        )


def _database(env: Mapping[str, str]) -> None:
    """Log in as the new configuration's database user. Compose builds
    ATC_DATABASE_URL from ATC_DB_USER, ATC_DB_PASSWORD and ATC_DB_NAME; a role
    or password the running database refuses would otherwise fail the backup
    or the migration only after the old API stopped."""
    url = env.get("ATC_DATABASE_URL")
    if not url:
        return
    import psycopg

    try:
        with psycopg.connect(url, connect_timeout=10) as connection:
            connection.execute("SELECT 1")
    except psycopg.Error:
        raise SettingError(
            "cannot log in to the database at ATC_DATABASE_URL: check"
            " ATC_DB_USER, ATC_DB_PASSWORD and ATC_DB_NAME",
            "ATC_DATABASE_URL",
            "ATC_DB_USER",
            "ATC_DB_PASSWORD",
            "ATC_DB_NAME",
        ) from None


_BECH32 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_BECH32_GEN = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)


def _bech32_valid(hrp: str, data: list[int]) -> bool:
    check = 1
    for value in [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp] + data:
        top = check >> 25
        check = (check & 0x1FFFFFF) << 5 ^ value
        for i, gen in enumerate(_BECH32_GEN):
            if top >> i & 1:
                check ^= gen
    return check == 1


def _backup_recipient(env: Mapping[str, str]) -> None:
    """The backup container encrypts to ATC_BACKUP_AGE_RECIPIENT with
    `age -r`, and release.sh's recovery snapshot runs only after the old API
    stopped, so a missing, mistyped or truncated key must fail here: an
    age-keygen X25519 public key, lowercase Bech32 `age1` + 32 bytes +
    checksum (age refuses the uppercase form)."""
    value = env.get("ATC_BACKUP_AGE_RECIPIENT", "")
    body = value[4:]
    data = [_BECH32.find(c) for c in body]
    if not (
        value.startswith("age1")
        and len(body) == 58  # 52 data groups (256 bits + 4 zero pad) + 6 check
        and -1 not in data
        and data[51] & 0xF == 0
        and _bech32_valid("age", data)
    ):
        raise SettingError(
            "ATC_BACKUP_AGE_RECIPIENT must be an age public key (age1…) from"
            " age-keygen",
            "ATC_BACKUP_AGE_RECIPIENT",
        )


# backup.sh's upload path: the VM account's token from the metadata server,
# then the Cloud Storage JSON API.
_METADATA = "http://169.254.169.254/computeMetadata/v1"
_STORAGE = "https://storage.googleapis.com/storage/v1"
_BUCKET = re.compile(r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]")
# backup.sh's upload modes.
_UPLOADS = ("gcs", "dir", "none")


def _backup_bucket(env: Mapping[str, str]) -> None:
    """With ATC_BACKUP_UPLOAD=gcs (compose's default), release.sh's recovery
    snapshot uploads to ATC_BACKUP_BUCKET only after the old API stopped, so a
    missing, nonexistent or inaccessible bucket must fail here. The account
    holds only roles/storage.objectCreator, so it asks testIamPermissions
    (which needs no permission of its own) for `storage.objects.create`: a
    nonexistent bucket answers 404, an inaccessible one 403 or without it.
    A mode backup.sh does not know would fail that snapshot too."""
    upload = env.get("ATC_BACKUP_UPLOAD") or "gcs"
    if upload not in _UPLOADS:
        raise SettingError(
            "ATC_BACKUP_UPLOAD must be one of: " + ", ".join(_UPLOADS),
            "ATC_BACKUP_UPLOAD",
        )
    if upload != "gcs":
        return
    import json
    import urllib.request

    names = ("ATC_BACKUP_BUCKET", "ATC_BACKUP_UPLOAD")
    bucket = env.get("ATC_BACKUP_BUCKET", "").removeprefix("gs://").rstrip("/")
    if not _BUCKET.fullmatch(bucket):
        raise SettingError(
            "ATC_BACKUP_BUCKET must name a Cloud Storage bucket (gs://name)", *names
        )
    try:
        request = urllib.request.Request(
            f"{_METADATA}/instance/service-accounts/default/token",
            headers={"Metadata-Flavor": "Google"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            token = json.load(response)["access_token"]
        request = urllib.request.Request(
            f"{_STORAGE}/b/{bucket}/iam/testPermissions"
            "?permissions=storage.objects.create",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            granted = json.load(response).get("permissions") or []
    except Exception:  # noqa: BLE001 — 404, 403, no token: the upload would fail
        granted = []
    if "storage.objects.create" not in granted:
        raise SettingError(
            "the VM's service account cannot create objects in ATC_BACKUP_BUCKET:"
            " check that the bucket exists and grants it"
            " roles/storage.objectCreator",
            *names,
        )


def preflight(env: Mapping[str, str] = os.environ) -> None:
    """release.sh's check, in the new image, of the settings, the server's
    production listen address, the backup's age recipient and bucket, and the
    database login before the old API stops. A failure exits 1 naming the type
    and the variables only, taken from `SettingError.names`, never parsed from
    the message: the allowlist's quotes the entry, a login, which must not
    reach the release journal (FR-012)."""
    try:
        Settings.from_env(env)
        _production_listen(options(env))
        _backup_recipient(env)
        _backup_bucket(env)
        _database(env)
    except Exception as exc:  # noqa: BLE001 — any message may quote a value
        names = sorted(set(exc.names)) if isinstance(exc, SettingError) else []
        print(
            f"settings preflight failed ({type(exc).__name__}): "
            + (", ".join(names) or "no variable named"),
            file=sys.stderr,
        )
        raise SystemExit(1) from None


def main() -> None:
    uvicorn.run(
        "atc.app:app",
        **options(),
        log_config=LOGGING,
        access_log=False,
        proxy_headers=True,
        forwarded_allow_ips="*",
        server_header=False,
        date_header=False,
    )


if __name__ == "__main__":
    main()
