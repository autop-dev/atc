"""PostgreSQL access: one pool, fail-closed transactions, readiness.

Ported from the transaction/readiness half of the core's `postgres_store.py`.
Every store call runs inside `Database.transaction()`, which (like the core)
re-checks the schema revision before handing out the connection: a database
that was rolled back, restored from an old backup, or migrated by a newer
release stops accepting work at the next transition, not at the next restart
(FR-010). The check is one indexed read of a table with a handful of rows.

Nothing here knows about tenants; tenancy is enforced one layer up, in
`atc.store`, where every workspace-scoped method takes its workspace id from a
`WorkspaceStore` that cannot be built without one.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout

from atc.db.errors import (
    Conflict,
    NotFound,
    Rejected,
    SchemaMismatch,
    SequenceGap,
    StaleLease,
    StateStoreError,
    StoreUnavailable,
)

__all__ = [
    "Conflict",
    "Database",
    "NotFound",
    "Rejected",
    "SchemaMismatch",
    "SequenceGap",
    "StaleLease",
    "StateStoreError",
    "StoreUnavailable",
]


class Database:
    """Pooled PostgreSQL with fail-closed revision verification."""

    def __init__(self, dsn: str, *, timeout: float = 5, max_size: int = 10):
        if not dsn:
            raise StoreUnavailable("ATC_DATABASE_URL is not configured")
        # Imported here, not at module level, so `python -m atc.db.migrate` does
        # not find its own module pre-imported by this package (runpy warning).
        from atc.db.migrate import expected_revision

        self.timeout = timeout
        self._dsn = dsn
        self._expected = expected_revision()
        self._versions = frozenset(self._expected)
        self._accepting_work = False
        self._group: ContextVar[Any] = ContextVar("atc_transaction_group", default=None)
        self._pool = ConnectionPool(
            conninfo=dsn,
            min_size=1,
            max_size=max_size,
            timeout=timeout,
            kwargs={"connect_timeout": max(1, int(timeout)), "row_factory": dict_row},
            open=False,
        )

    @property
    def accepting_work(self) -> bool:
        return self._accepting_work

    def open(self) -> None:
        # wait=False: startup must not block on a database that is still
        # booting; readiness reports it instead.
        self._pool.open(wait=False)

    def close(self) -> None:
        self._pool.close()

    @contextlib.contextmanager
    def isolated_session(self) -> Iterator[Any]:
        """A verified session for locks held across pooled transactions."""
        with psycopg.connect(
            self._dsn,
            autocommit=True,
            connect_timeout=max(1, int(self.timeout)),
            row_factory=dict_row,
        ) as connection:
            self._verify_versions(connection)
            yield connection

    @contextlib.contextmanager
    def transaction_group(self) -> Iterator[Any]:
        """Commit a group of store calls together, with a savepoint per call."""
        with self.transaction() as connection:
            marker = self._group.set(connection)
            try:
                yield connection
            finally:
                self._group.reset(marker)

    @contextlib.contextmanager
    def transaction(self, *, verify_revision: bool = True) -> Iterator[Any]:
        """One transaction; commits on normal exit, rolls back on any raise."""
        try:
            if (connection := self._group.get()) is not None:
                with connection.transaction():
                    yield connection
                return
            self.open()
            with self._pool.connection() as connection, connection.transaction():
                if verify_revision:
                    self._verify_versions(connection)
                yield connection
        except SchemaMismatch:
            self._accepting_work = False
            raise
        except (
            psycopg.errors.InvalidSchemaName,
            psycopg.errors.UndefinedColumn,
            psycopg.errors.UndefinedTable,
        ) as exc:
            self._accepting_work = False
            raise SchemaMismatch("unsupported PostgreSQL schema revision") from exc
        except (PoolTimeout, psycopg.OperationalError, psycopg.InterfaceError) as exc:
            self._accepting_work = False
            raise StoreUnavailable("PostgreSQL is unavailable") from exc

    def _verify_versions(self, connection: Any) -> None:
        with connection.cursor() as cursor:
            cursor.execute("SELECT version FROM schema_migrations")
            versions = frozenset(int(row["version"]) for row in cursor.fetchall())
        if versions != self._versions:
            raise SchemaMismatch("unsupported PostgreSQL schema revision")

    def readiness(self) -> None:
        """Connectivity plus the exact (version, checksum) set this release owns."""
        with self.transaction(verify_revision=False) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT version, checksum FROM schema_migrations")
                applied = {int(r["version"]): r["checksum"] for r in cursor.fetchall()}
            from atc.db.migrate import check_revision

            try:
                check_revision(applied, self._expected)
            except SchemaMismatch:
                self._accepting_work = False
                raise
        self._accepting_work = True

    def execute(self, statement: str, params: Any = None) -> None:
        """Test-only escape hatch (as in the core) to fabricate edge states."""
        with self.transaction(verify_revision=False) as connection:
            connection.execute(statement, params)
