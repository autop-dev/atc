"""Migration runner: ordered, recorded, tamper-evident, single-writer."""

from __future__ import annotations

import concurrent.futures
import pathlib
import uuid

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from atc.db import Database, SchemaMismatch, StoreUnavailable
from atc.db.migrate import Migration, load_migrations, migrate
from tests.conftest import TEST_DATABASE_URL, requires_db

ALL = [m.version for m in load_migrations()]


def test_repository_migrations_are_contiguous_and_named():
    migrations = load_migrations()
    assert [m.version for m in migrations] == list(range(1, len(migrations) + 1))
    assert migrations[0].name == "control_plane"
    assert [(m.version, m.name) for m in migrations[-6:]] == [
        (27, "account_access_levels"),
        (28, "local_forge"),
        (29, "forge_comments"),
        (30, "forge_links_statuses"),
        (31, "forge_reviews"),
        (32, "forge_events"),
    ]


def test_bad_file_names_and_gaps_are_rejected(tmp_path: pathlib.Path):
    (tmp_path / "0001_ok.sql").write_text("SELECT 1;")
    (tmp_path / "0003_gap.sql").write_text("SELECT 1;")
    with pytest.raises(SchemaMismatch, match="contiguous"):
        load_migrations(tmp_path)
    (tmp_path / "0003_gap.sql").unlink()
    (tmp_path / "2_bad.sql").write_text("SELECT 1;")
    with pytest.raises(SchemaMismatch, match="not understood"):
        load_migrations(tmp_path)


def test_missing_database_url_fails_closed():
    with pytest.raises(StoreUnavailable):
        migrate("")
    with pytest.raises(StoreUnavailable):
        Database("")


@pytest.fixture
def scratch_url():
    """A brand-new database on the test server, dropped afterwards."""
    if not TEST_DATABASE_URL:
        pytest.skip("set ATC_TEST_DATABASE_URL to run store tests")
    name = f"atc_migrate_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    params = conninfo_to_dict(TEST_DATABASE_URL)
    params["dbname"] = name
    try:
        yield make_conninfo(**params)
    finally:
        with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


@requires_db
def test_migrate_is_idempotent_and_readiness_follows_the_revision(scratch_url):
    db = Database(scratch_url)
    try:
        with pytest.raises(SchemaMismatch):
            db.readiness()  # empty database: not ready
        assert migrate(scratch_url) == ALL
        assert migrate(scratch_url) == []
        db.readiness()
        assert db.accepting_work
    finally:
        db.close()


@requires_db
def test_pre_cleanup_0001_checksum_migrates_to_head_and_is_ready(scratch_url):
    migrations = load_migrations()
    migrate(scratch_url, migrations=migrations[:1])
    historical_checksum = (
        "27eea1b5f337a1519fb3292170e5ed06aeec3dd87860ebbeeb8a1e6c56db8848"
    )
    with psycopg.connect(scratch_url, autocommit=True) as conn:
        conn.execute(
            "UPDATE schema_migrations SET checksum = %s WHERE version = 1",
            (historical_checksum,),
        )

    assert migrate(scratch_url) == [m.version for m in migrations[1:]]
    with psycopg.connect(scratch_url) as conn:
        assert conn.execute(
            "SELECT checksum FROM schema_migrations WHERE version = 1"
        ).fetchone() == (historical_checksum,)
    db = Database(scratch_url)
    try:
        db.readiness()
        assert db.accepting_work
    finally:
        db.close()


@requires_db
def test_runner_console_upgrade_preserves_existing_runners(scratch_url):
    """Apply spec 028 after all of main's already-published migrations."""
    migrations = load_migrations()
    assert migrations[12].name == "session_org_candidates"
    assert [m.name for m in migrations[13:16]] == [
        "runner_control",
        "plane_facts",
        "runner_load_samples",
    ]
    migrate(scratch_url, migrations=migrations[:13])
    with psycopg.connect(scratch_url, autocommit=True) as conn:
        tenant = conn.execute(
            "INSERT INTO tenants (github_user_id, login) VALUES (1, 'old') RETURNING id"
        ).fetchone()[0]
        workspace = conn.execute(
            "INSERT INTO workspaces (tenant_id, name) VALUES (%s, 'old') RETURNING id",
            (tenant,),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO runners (workspace_id, name, build_tag) "
            "VALUES (%s, 'old', 'autop/0.2.2')",
            (workspace,),
        )
        before = conn.execute(
            "SELECT xmin::text, id, workspace_id, name, build_tag FROM runners"
        ).fetchone()
        applied = conn.execute(
            "SELECT version, checksum FROM schema_migrations ORDER BY version"
        ).fetchall()

    assert migrate(scratch_url) == [m.version for m in migrations[13:]]
    assert migrate(scratch_url) == []
    with psycopg.connect(scratch_url) as conn:
        after = conn.execute(
            "SELECT xmin::text, id, workspace_id, name, build_tag, "
            "execution, helper, control FROM runners"
        ).fetchone()
        assert after[:-3] == before
        assert after[-3:] == (None, False, None)
        assert (
            conn.execute(
                "SELECT version, checksum FROM schema_migrations "
                "WHERE version <= 13 ORDER BY version"
            ).fetchall()
            == applied
        )
        assert conn.execute("SELECT count(*) FROM plane_facts").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM runner_load_samples").fetchone() == (
            0,
        )


@requires_db
def test_workspace_viewer_upgrade_preserves_existing_ownership(scratch_url):
    migrations = load_migrations()
    assert migrations[16].name == "workspace_viewers"
    migrate(scratch_url, migrations=migrations[:16])
    with psycopg.connect(scratch_url, autocommit=True) as conn:
        tenant = conn.execute(
            "INSERT INTO tenants (github_user_id, login) VALUES (42, 'owner') "
            "RETURNING id"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO workspaces (tenant_id, name, is_default) "
            "VALUES (%s, 'owned', true)",
            (tenant,),
        )
        before = conn.execute(
            "SELECT xmin::text, id, tenant_id, name, is_default FROM workspaces"
        ).fetchall()
        applied = conn.execute(
            "SELECT version, checksum FROM schema_migrations ORDER BY version"
        ).fetchall()

    assert migrate(scratch_url) == [m.version for m in migrations[16:]]
    assert migrate(scratch_url) == []
    with psycopg.connect(scratch_url) as conn:
        assert (
            conn.execute(
                "SELECT xmin::text, id, tenant_id, name, is_default FROM workspaces"
            ).fetchall()
            == before
        )
        assert conn.execute("SELECT count(*) FROM workspace_viewers").fetchone() == (0,)
        assert (
            conn.execute(
                "SELECT version, checksum FROM schema_migrations "
                "WHERE version <= 16 ORDER BY version"
            ).fetchall()
            == applied
        )


@requires_db
def test_authoring_profile_upgrade_preserves_old_choices_and_accepts_profile_ids(
    scratch_url,
):
    migrations = load_migrations()
    assert migrations[18].name == "authoring_profile_ids"
    migrate(scratch_url, migrations=migrations[:18])
    with psycopg.connect(scratch_url, autocommit=True) as conn:
        tenant = conn.execute(
            "INSERT INTO tenants (github_user_id, login) VALUES (42, 'owner') "
            "RETURNING id"
        ).fetchone()[0]
        workspace = conn.execute(
            "INSERT INTO workspaces (tenant_id, name) VALUES (%s, 'owned') "
            "RETURNING id",
            (tenant,),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO github_accounts (id, login, type) "
            "VALUES (1, 'acme', 'Organization')"
        )
        conn.execute(
            "INSERT INTO github_repos (id, account_id, full_name) "
            "VALUES (1, 1, 'acme/control')"
        )
        conn.execute(
            "INSERT INTO workspace_orgs (workspace_id, account_id, role) "
            "VALUES (%s, 1, 'admin')",
            (workspace,),
        )
        project = conn.execute(
            "INSERT INTO projects (workspace_id, account_id, name, slug, "
            "board_number, board_node_id, control_repo_id) "
            "VALUES (%s, 1, 'P', 'p', 1, 'PVT_1', 1) RETURNING id",
            (workspace,),
        ).fetchone()[0]
        rows = conn.execute(
            "INSERT INTO authoring_sessions "
            "(workspace_id, project_id, branch, model) VALUES "
            "(%s, %s, 'authoring/fable', 'fable'), "
            "(%s, %s, 'authoring/astra', 'astra'), "
            "(%s, %s, 'authoring/default', NULL) RETURNING id, model",
            (workspace, project, workspace, project, workspace, project),
        ).fetchall()
        default_id = next(row[0] for row in rows if row[1] is None)

    assert migrate(scratch_url, migrations=migrations[:19]) == [19]
    assert migrate(scratch_url, migrations=migrations[:19]) == []
    with psycopg.connect(scratch_url, autocommit=True) as conn:
        assert conn.execute(
            "SELECT model FROM authoring_sessions ORDER BY branch"
        ).fetchall() == [("astra",), (None,), ("fable",)]
        conn.execute(
            "UPDATE authoring_sessions SET model = 'configured-high-reasoning' "
            "WHERE id = %s",
            (default_id,),
        )
        assert conn.execute(
            "SELECT model FROM authoring_sessions WHERE id = %s", (default_id,)
        ).fetchone() == ("configured-high-reasoning",)
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "UPDATE authoring_sessions SET model = '' WHERE id = %s",
                (default_id,),
            )


@requires_db
def test_lease_source_upgrade_preserves_capacity_attribution(scratch_url):
    migrations = load_migrations()
    migrate(scratch_url, migrations=migrations[:21])
    with psycopg.connect(scratch_url, autocommit=True) as conn:
        tenant = conn.execute(
            "INSERT INTO tenants (github_user_id, login) VALUES (1, 'member') RETURNING id"
        ).fetchone()[0]
        workspaces = [
            conn.execute(
                "INSERT INTO workspaces (tenant_id, name) VALUES (%s, %s) RETURNING id",
                (tenant, name),
            ).fetchone()[0]
            for name in ("source", "project")
        ]
        source = conn.execute(
            "INSERT INTO runners (workspace_id, name) VALUES (%s, 'source') RETURNING id",
            (workspaces[0],),
        ).fetchone()[0]
        shadow = conn.execute(
            "INSERT INTO runners (workspace_id, name, source_workspace_id, "
            "source_runner_id) VALUES (%s, 'shadow', %s, %s) RETURNING id",
            (workspaces[1], workspaces[0], source),
        ).fetchone()[0]
        # Isolate the upgrade from job/attempt setup in this disposable database.
        for (constraint,) in conn.execute(
            "SELECT conname FROM pg_constraint WHERE contype = 'f' "
            "AND conrelid = 'leases'::regclass"
        ).fetchall():
            conn.execute(f'ALTER TABLE leases DROP CONSTRAINT "{constraint}"')
        for workspace, runner in zip(workspaces, (source, shadow), strict=True):
            conn.execute(
                "INSERT INTO leases (workspace_id, job_id, attempt_id, runner_id, "
                "epoch, expires_at) VALUES (%s, %s, %s, %s, 1, "
                "CURRENT_TIMESTAMP + INTERVAL '1 hour')",
                (workspace, uuid.uuid4(), uuid.uuid4(), str(runner)),
            )
        before = conn.execute("SELECT * FROM leases ORDER BY runner_id").fetchall()

    assert migrate(scratch_url) == [m.version for m in migrations[21:]]
    with psycopg.connect(scratch_url) as conn:
        conn.execute("DELETE FROM runners WHERE id = %s", (shadow,))
        after = conn.execute("SELECT * FROM leases ORDER BY runner_id").fetchall()
    assert [row[:-2] for row in after] == before
    assert [row[-2:] for row in after] == [(workspaces[0], source)] * 2


@requires_db
def test_new_migration_applies_and_old_code_refuses_newer_database(scratch_url):
    base = load_migrations()
    extra = Migration(len(base) + 1, "extra", "CREATE TABLE extra (id INT);")
    migrate(scratch_url)
    assert migrate(scratch_url, migrations=[*base, extra]) == [extra.version]
    # This release (without `extra`) must not run against the newer schema.
    with pytest.raises(SchemaMismatch, match="does not know"):
        migrate(scratch_url)
    db = Database(scratch_url)
    try:
        with pytest.raises(SchemaMismatch):
            db.readiness()
    finally:
        db.close()


@requires_db
def test_an_edited_applied_migration_is_detected(scratch_url):
    migrate(scratch_url)
    with psycopg.connect(scratch_url, autocommit=True) as conn:
        conn.execute("UPDATE schema_migrations SET checksum = 'tampered'")
    with pytest.raises(SchemaMismatch, match="changed after apply"):
        migrate(scratch_url)
    db = Database(scratch_url)
    try:
        with pytest.raises(SchemaMismatch):
            db.readiness()
    finally:
        db.close()


@requires_db
def test_concurrent_migrate_runs_apply_once(scratch_url):
    """Two `migrate` containers on a redeploy: the advisory lock serialises."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: migrate(scratch_url), range(4)))
    assert sorted(results) == [[], [], [], ALL]


@requires_db
def test_a_failing_migration_leaves_nothing_behind(scratch_url):
    base = load_migrations()
    broken = Migration(
        len(base) + 1, "broken", "CREATE TABLE ok (id INT); SELECT nope;"
    )
    with pytest.raises(StoreUnavailable):
        migrate(scratch_url, migrations=[*base, broken])
    with psycopg.connect(scratch_url) as conn:
        tables = conn.execute(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema = 'public'"
        ).fetchone()[0]
    assert tables == 0  # the whole run rolled back, including 0001…


@requires_db
def test_0006_adds_nullable_execution_end(scratch_url):
    """Spec 004 US1: one additive nullable column; rows that existed before it
    are neither backfilled nor rewritten."""
    base = load_migrations()
    assert base[5].name == "attempt_execution_end"
    migrate(scratch_url, migrations=base[:5])
    with psycopg.connect(scratch_url, autocommit=True) as conn:
        # Only the attempt row matters here: in this scratch database, drop
        # the foreign key to its job instead of building tenant and job rows.
        (fk,) = conn.execute(
            "SELECT conname FROM pg_constraint WHERE contype = 'f' "
            "AND conrelid = 'attempts'::regclass"
        ).fetchone()
        conn.execute(f'ALTER TABLE attempts DROP CONSTRAINT "{fk}"')
        conn.execute(
            "INSERT INTO attempts (id, workspace_id, job_id, ordinal, runner_id, "
            "state, created_at, updated_at) VALUES (%s, %s, %s, 1, 'r', 'succeeded', "
            "'2026-09-01T12:00:00Z', '2026-09-01T12:01:00Z')",
            (uuid.uuid4(), uuid.uuid4(), uuid.uuid4()),
        )
        before = conn.execute("SELECT xmin::text, * FROM attempts").fetchone()

    assert migrate(scratch_url) == [m.version for m in base[5:]]

    with psycopg.connect(scratch_url) as conn:
        nullable, kind = conn.execute(
            "SELECT is_nullable, data_type FROM information_schema.columns "
            "WHERE table_name = 'attempts' AND column_name = 'execution_ended_at'"
        ).fetchone()
        after = conn.execute(
            "SELECT xmin::text, id, workspace_id, job_id, ordinal, runner_id, state, "
            "outcome, created_at, updated_at, protocol, runner_tag, plane_tag, "
            "claim_request_id, execution_ended_at FROM attempts"
        ).fetchone()
    assert (nullable, kind) == ("YES", "timestamp with time zone")
    assert after[-1] is None  # no backfill
    assert after[:-1] == before  # same row version: nothing was rewritten


@requires_db
def test_0007_adds_nullable_service_info(scratch_url):
    """Spec 004 US4: one additive nullable JSONB column; existing rows are
    neither backfilled nor rewritten."""
    base = load_migrations()
    assert base[6].name == "attempt_service_info"
    migrate(scratch_url, migrations=base[:6])
    with psycopg.connect(scratch_url, autocommit=True) as conn:
        (fk,) = conn.execute(
            "SELECT conname FROM pg_constraint WHERE contype = 'f' "
            "AND conrelid = 'attempts'::regclass"
        ).fetchone()
        conn.execute(f'ALTER TABLE attempts DROP CONSTRAINT "{fk}"')
        conn.execute(
            "INSERT INTO attempts (id, workspace_id, job_id, ordinal, runner_id, "
            "state, created_at, updated_at) VALUES (%s, %s, %s, 1, 'r', 'succeeded', "
            "'2026-09-01T12:00:00Z', '2026-09-01T12:01:00Z')",
            (uuid.uuid4(), uuid.uuid4(), uuid.uuid4()),
        )
        before = conn.execute("SELECT xmin::text, * FROM attempts").fetchone()

    assert migrate(scratch_url) == [m.version for m in base[6:]]

    with psycopg.connect(scratch_url) as conn:
        nullable, kind = conn.execute(
            "SELECT is_nullable, data_type FROM information_schema.columns "
            "WHERE table_name = 'attempts' AND column_name = 'service_info'"
        ).fetchone()
        after = conn.execute(
            "SELECT xmin::text, id, workspace_id, job_id, ordinal, runner_id, state, "
            "outcome, created_at, updated_at, protocol, runner_tag, plane_tag, "
            "claim_request_id, execution_ended_at, service_info FROM attempts"
        ).fetchone()
    assert (nullable, kind) == ("YES", "jsonb")
    assert after[-1] is None  # no backfill
    assert after[:-1] == before  # same row version: nothing was rewritten
