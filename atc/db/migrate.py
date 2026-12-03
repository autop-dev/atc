"""Apply `db/migrations/NNNN_name.sql` in order; verify the applied revision.

Invoked by the `migrate` Compose service before the plane starts
(`python -m atc.db.migrate`), and by the test suite against a disposable
database. Ported from the core's `migrate_database` with three additions the
core's single-file migration did not need:

* **Ordered, recorded files.** Each file's integer prefix is its version; the
  runner records (version, name, SHA-256) in `schema_migrations`.
* **Tamper and drift detection.** A recorded migration whose file checksum
  changed, or a recorded version this code does not know (a newer release ran
  against this database), is a `SchemaMismatch`: the plane refuses to run
  rather than guess which schema it is talking to.
* **One writer.** The whole run holds a transaction-scoped advisory lock, so two
  `migrate` containers racing on a redeploy serialise instead of both applying
  version N. PostgreSQL DDL is transactional, so a failed run leaves nothing.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
import pathlib
import re
import sys
from typing import Any

import psycopg

from atc.db.errors import SchemaMismatch, StoreUnavailable

MIGRATIONS_DIR = (
    pathlib.Path(__file__).resolve().parent.parent.parent / "db" / "migrations"
)
_NAME = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")
# Arbitrary constant; only needs to be stable and unique to this purpose.
_ADVISORY_LOCK_KEY = 0x41544300  # "ATC\0"
# Keying by the current checksum makes this allowance expire on another edit.
_ACCEPTED_PRIOR_CHECKSUMS = {
    (1, "a5ba84710ee15bd5b95c37700422e722ab1fd9b73a1283cccb7363f38b85792b"): {
        "27eea1b5f337a1519fb3292170e5ed06aeec3dd87860ebbeeb8a1e6c56db8848"
    }
}

_BOOTSTRAP = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    checksum TEXT NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""


@dataclasses.dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode()).hexdigest()


def load_migrations(directory: pathlib.Path = MIGRATIONS_DIR) -> list[Migration]:
    found: list[Migration] = []
    for path in sorted(directory.glob("*.sql")):
        match = _NAME.match(path.name)
        if match is None:
            raise SchemaMismatch(f"migration file name not understood: {path.name}")
        found.append(Migration(int(match[1]), match[2], path.read_text()))
    versions = [m.version for m in found]
    if versions != list(range(1, len(found) + 1)):
        raise SchemaMismatch("migration versions must be contiguous from 0001")
    return found


def expected_revision(migrations: list[Migration] | None = None) -> dict[int, str]:
    """{version: checksum} this release requires the database to have applied."""
    return {m.version: m.checksum for m in (migrations or load_migrations())}


def check_revision(applied: dict[int, str], expected: dict[int, str]) -> None:
    """Require the expected revision or one explicitly compatible checksum."""
    unknown = sorted(set(applied) - set(expected))
    if unknown:
        raise SchemaMismatch(
            f"database has migrations this release does not know: {unknown}"
        )
    changed = sorted(
        version
        for version, checksum in applied.items()
        if checksum != expected[version]
        and checksum
        not in _ACCEPTED_PRIOR_CHECKSUMS.get((version, expected[version]), ())
    )
    if changed:
        raise SchemaMismatch(f"applied migrations changed after apply: {changed}")
    missing = sorted(set(expected) - set(applied))
    if missing:
        raise SchemaMismatch(f"database is missing migrations: {missing}")


def _applied(cursor: Any) -> dict[int, str]:
    cursor.execute("SELECT version, checksum FROM schema_migrations")
    return {int(version): checksum for version, checksum in cursor.fetchall()}


def migrate(
    dsn: str,
    *,
    migrations: list[Migration] | None = None,
    timeout: float = 5,
) -> list[int]:
    """Apply pending migrations; return the versions applied by this call."""
    if not dsn:
        raise StoreUnavailable("ATC_DATABASE_URL is not configured")
    migrations = load_migrations() if migrations is None else migrations
    expected = expected_revision(migrations)
    try:
        connection = psycopg.connect(dsn, connect_timeout=max(1, int(timeout)))
    except psycopg.OperationalError as exc:
        raise StoreUnavailable("PostgreSQL is unavailable") from exc
    applied_now: list[int] = []
    with connection:
        try:
            with connection.transaction(), connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(%s)", (_ADVISORY_LOCK_KEY,)
                )
                cursor.execute(_BOOTSTRAP)
                applied = _applied(cursor)
                check_revision(
                    applied, {v: c for v, c in expected.items() if v in applied}
                )
                for migration in migrations:
                    if migration.version in applied:
                        continue
                    cursor.execute(migration.sql)
                    cursor.execute(
                        "INSERT INTO schema_migrations (version, name, checksum) "
                        "VALUES (%s, %s, %s)",
                        (migration.version, migration.name, migration.checksum),
                    )
                    applied_now.append(migration.version)
        except psycopg.Error as exc:
            raise StoreUnavailable("PostgreSQL migration could not complete") from exc
    return applied_now


def main() -> int:
    dsn = os.environ.get("ATC_DATABASE_URL", "")
    try:
        applied = migrate(dsn)
    except (StoreUnavailable, SchemaMismatch) as exc:
        print(f"database migration failed: {exc}", file=sys.stderr)
        return 1
    revision = max(expected_revision(), default=0)
    print(
        f"database migration complete: applied {applied or 'nothing'}; "
        f"schema revision {revision}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
