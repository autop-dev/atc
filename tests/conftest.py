"""Hermetic environment for the suite.

Mirrors the Autopilot core's discipline: scrub every `ATC_*` variable and every
credential-shaped variable before the first import of `atc`, so a developer's
shell (or an inherited receiver `.env`) can never make the suite assert
production settings — or, worse, hand a real token to code whose whole point is
that there is none. `test_settings.py::test_suite_env_is_clean` guards this.

The suite also runs inside Autop jobs. Those jobs put their guarded git shim on
`PATH` and in `GIT_EXEC_PATH`; if inherited, the seam fixture's `_git` and the
nested runner's `job_env` both discover that outer shim instead of real git.
Undoing only the current job's shim paths follows spec 055's decision while
leaving developer and CI environments unchanged.
"""

from __future__ import annotations

import hashlib
import os
import pathlib
import sys
from collections.abc import Mapping

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from atc.settings import FORBIDDEN_ENV_KEYS, FORBIDDEN_ENV_PREFIXES
from tests import sharding


def undone(env: Mapping[str, str]) -> dict[str, str]:
    """Return ``env`` without the current job's git shim paths."""
    clean = dict(env)
    socket = clean.get("AUTOP_TOKEN_SOCKET")
    if not socket:
        return clean

    job_dir = os.path.dirname(socket)
    real_job_dir = os.path.realpath(job_dir)

    def under_job_dir(path: str) -> bool:
        real_path = os.path.realpath(path)
        return (
            path == job_dir
            or path.startswith(job_dir + os.sep)
            or (
                real_path == real_job_dir or real_path.startswith(real_job_dir + os.sep)
            )
        )

    # The Codex executor adds a second shim dir, `autop-codex-*/bin`, beside the
    # job dir; its `git` execs the job's shim by absolute path, so stripping the
    # job dir alone still leaves every fixture push guarded.
    temp_root = os.path.dirname(real_job_dir)

    def codex_shim(path: str) -> bool:
        bin_dir = os.path.realpath(path)
        parent = os.path.dirname(bin_dir)
        return (
            os.path.basename(bin_dir) == "bin"
            and os.path.basename(parent).startswith("autop-codex-")
            and os.path.dirname(parent) == temp_root
        )

    if "PATH" in clean:
        clean["PATH"] = os.pathsep.join(
            path
            for path in clean["PATH"].split(os.pathsep)
            if not under_job_dir(path) and not codex_shim(path)
        )
    if "GIT_EXEC_PATH" in clean and under_job_dir(clean["GIT_EXEC_PATH"]):
        del clean["GIT_EXEC_PATH"]
    return clean


# The one variable the suite reads on purpose: a *disposable* database. Captured
# before the scrub so no test can mistake it for production configuration.
# pytest-xdist workers are spawned after this scrub and inherit the scrubbed
# environment, so the controller relays the value under a name outside the
# `ATC_` namespace: no `atc` code reads it, and each worker picks it up here.
_RELAY = "PYTEST_ATC_TEST_DATABASE_URL"
TEST_DATABASE_URL = os.environ.get("ATC_TEST_DATABASE_URL") or os.environ.get(
    _RELAY, ""
)

_JOB_DIR_RELAY = "PYTEST_ATC_UNDONE_JOB_DIR"
UNDONE_JOB_DIR = (
    os.path.dirname(os.environ["AUTOP_TOKEN_SOCKET"])
    if os.environ.get("AUTOP_TOKEN_SOCKET")
    else os.environ.get(_JOB_DIR_RELAY)
)

# The runner checkout `test_seam.py` drives. An Autop job stages the revision it
# is meant to be tested against and names it in AUTOP_READ_REPO_RUNNER; the
# `runner` clone beside the worktree is whatever that machine last fetched, and
# a stale one failed epic #81's finalize twice. Relayed like the database.
_RUNNER_RELAY = "PYTEST_ATC_RUNNER_CHECKOUT"
_pinned_runner = os.environ.get("AUTOP_READ_REPO_RUNNER") or os.environ.get(
    _RUNNER_RELAY
)
RUNNER_CHECKOUT = pathlib.Path(
    _pinned_runner or pathlib.Path(__file__).resolve().parents[2] / "runner"
)

_undone = undone(os.environ)
os.environ.clear()
os.environ.update(_undone)
del _undone
for _key in list(os.environ):
    if (
        _key.startswith(("ATC_", "AUTOP_", "GIT_CONFIG_", *FORBIDDEN_ENV_PREFIXES))
        or _key in FORBIDDEN_ENV_KEYS
    ):
        del os.environ[_key]
if TEST_DATABASE_URL:
    os.environ[_RELAY] = TEST_DATABASE_URL
if UNDONE_JOB_DIR:
    os.environ[_JOB_DIR_RELAY] = UNDONE_JOB_DIR
if _pinned_runner:
    os.environ[_RUNNER_RELAY] = _pinned_runner

# CI's `tests` matrix runs one shard of the collection per job (ci.yml, PR runs). The
# names start with `PYTEST_`, not `ATC_`, so the scrub above keeps them and no
# `atc` code can read them; with neither set (every local run) nothing shards.
_SHARD_VARS = ("PYTEST_ATC_SHARD", "PYTEST_ATC_SHARD_COUNT")


def _shard_selection(environ: Mapping[str, str]) -> tuple[int, int] | None:
    """(index, count) from the two shard variables, or None when both are unset."""
    raw = [environ.get(name) for name in _SHARD_VARS]
    if raw == [None, None]:
        return None
    if None in raw:
        raise pytest.UsageError(f"set both {' and '.join(_SHARD_VARS)}, or neither")
    try:
        index, count = int(raw[0]), int(raw[1])
    except ValueError:
        raise pytest.UsageError(
            f"{_SHARD_VARS[0]}={raw[0]!r} and {_SHARD_VARS[1]}={raw[1]!r} "
            "must be integers"
        ) from None
    if count < 1 or index not in range(count):
        raise pytest.UsageError(
            f"{_SHARD_VARS[0]}={index} is outside range({_SHARD_VARS[1]}={count})"
        )
    return index, count


SHARD = _shard_selection(os.environ)


def pytest_report_header(config):
    if SHARD is not None:
        return f"shard {SHARD[0]} of {SHARD[1]} (index and count from ci.yml's matrix)"


def pytest_collection_modifyitems(config, items):
    """Keep this shard's tests. Runs in every xdist worker over the same
    collection, and `sharding.assign` is pure, so the workers agree."""
    if SHARD is None:
        return
    index, count = SHARD
    mapping = sharding.assign((item.nodeid for item in items), count)
    kept = [item for item in items if mapping[item.nodeid] == index]
    dropped = [item for item in items if mapping[item.nodeid] != index]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
    items[:] = kept


@pytest.fixture
def clean_env() -> dict[str, str]:
    """A minimal, valid plane environment for building `Settings`."""
    return {
        "ATC_PUBLIC_URL": "https://api.example.test",
        "ATC_WEB_ORIGIN": "https://app.example.test",
        "ATC_SESSION_SECRET": "test-session-secret",
    }


requires_db = pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="set ATC_TEST_DATABASE_URL to run store tests"
)

_TENANT_TABLES = (
    "authoring_messages, authoring_sessions, "
    "plane_actions, review_posts, audit_log, missed_feedback, orphan_handoffs, "
    "pushed_branch_heads, "
    "sweep_runs, pr_snapshots, "
    "board_snapshots, project_runtime_state, provider_circuits, retry_state, "
    "escalations, policy_holds, reservations, job_events, locks, leases, attempts, "
    "jobs, runner_capabilities, runner_credentials, runners, project_repos, "
    "projects, workspace_orgs, webhook_redeliveries, webhook_deliveries, "
    "forge_events, forge_reviews, forge_labels, forge_items, forge_repos, "
    "installation_repos, "
    "github_repos, app_installations, github_accounts, sessions, oauth_states, "
    "workspace_viewers, workspaces, tenants, waitlist, plane_facts, runner_load_samples"
)


def session_dbname(
    base: str | None, worker: str | None, job_dir: str | None
) -> str | None:
    """The database this session owns, or None to reuse the configured one.

    A runner that offers a shared test PostgreSQL (the runner
    `test_postgres` setting) can run two atc jobs against the same server
    at once. Each job's names carry a stable hash of its job directory, so one
    job's `DROP DATABASE ... WITH (FORCE)` can never reach another's. Local
    runs (no job directory) keep the historical names.
    """
    job = "j" + hashlib.sha256(job_dir.encode()).hexdigest()[:10] if job_dir else None
    parts = [part for part in (job, worker) if part]
    if not parts:
        return None
    return "_".join([base or "atc_test", *parts])


@pytest.fixture(scope="session")
def migrated_url():
    """Rebuild a disposable database from the migrations once per session.

    Under pytest-xdist (pytest.ini runs `-n auto`) every worker gets its own
    database, `<dbname>_<worker>`, created on the same server: workers share
    nothing, so the `db` fixture's reset can never wipe another worker's rows
    mid-test. A serial local run (`-n 0`) keeps using the configured database
    itself. Inside an Autop job every name also carries the job's hash
    (`session_dbname`), and the job's databases are dropped when the session
    ends so a long-lived runner server does not accumulate them.
    """
    if not TEST_DATABASE_URL:
        pytest.skip("set ATC_TEST_DATABASE_URL to run store tests")
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    from atc.db.migrate import migrate

    params = conninfo_to_dict(TEST_DATABASE_URL)
    dbname = session_dbname(
        params.get("dbname"), os.environ.get("PYTEST_XDIST_WORKER"), UNDONE_JOB_DIR
    )
    if dbname:
        params["dbname"] = dbname
        url = make_conninfo(**params)
        with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')
            admin.execute(f'CREATE DATABASE "{dbname}"')
    else:
        url = TEST_DATABASE_URL
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("DROP SCHEMA public CASCADE")
            conn.execute("CREATE SCHEMA public")
    migrate(url)
    yield url
    if dbname and UNDONE_JOB_DIR:
        with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')


@pytest.fixture(scope="session")
def _reset_sql(migrated_url) -> str:
    """One round trip that empties every tenant table and restarts identities.

    `TRUNCATE … CASCADE` on 35 tables cost ~120 ms per test (new relfilenodes
    for every table and index) and was a third of the suite's wall clock;
    `DELETE` on the few rows a test writes costs ~3 ms. Deleting needs
    children before parents, so the order is derived from the schema's own
    foreign keys rather than hand-maintained, and identities restart as
    `RESTART IDENTITY` did, so ids stay deterministic per test.
    """
    import graphlib

    import psycopg

    tables = [t.strip() for t in _TENANT_TABLES.split(",")]
    with psycopg.connect(migrated_url) as conn:
        edges = conn.execute(
            """
            SELECT c.conrelid::regclass::text, c.confrelid::regclass::text
              FROM pg_constraint c
             WHERE c.contype = 'f' AND c.conrelid <> c.confrelid
            """
        ).fetchall()
        identities = conn.execute(
            """
            SELECT table_name, column_name FROM information_schema.columns
             WHERE table_schema = 'public' AND is_identity = 'YES'
            """
        ).fetchall()
    # A table must be emptied before every table it references: parents depend
    # on their children having gone first. A cycle raises CycleError here,
    # loudly, instead of a foreign-key violation in some unrelated test.
    order = graphlib.TopologicalSorter({t: set() for t in tables})
    for child, parent in edges:
        if child in tables and parent in tables:
            order.add(parent, child)
    statements = [f"DELETE FROM {t};" for t in order.static_order()]
    statements += [
        f"ALTER TABLE {t} ALTER COLUMN {c} RESTART;"
        for t, c in identities
        if t in tables
    ]
    return "\n".join(statements)


@pytest.fixture
def db(migrated_url, _reset_sql):
    from atc.db import Database

    database = Database(migrated_url, max_size=40)
    database.execute(_reset_sql)
    try:
        yield database
    finally:
        database.close()


@pytest.fixture
def fake():
    from tests.fakegithub import FakeGitHub

    return FakeGitHub()


@pytest.fixture
def api(db, fake, migrated_url):
    from tests.harness import Harness

    return Harness(db, fake, migrated_url)


@pytest.fixture
def runner_world(api):
    """alice's side of the runner world (tests/runnerworld.py)."""
    from tests.runnerworld import ACME, API_REPO, CTL_REPO, _tenant

    alice, project = _tenant(api, "alice", 42, ACME, [API_REPO, CTL_REPO], "PVT_a")
    return api, alice, project
