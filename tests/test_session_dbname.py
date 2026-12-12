"""Per-job test database names (control C99): concurrent atc jobs sharing a
runner's test PostgreSQL must never drop each other's databases."""

from tests.conftest import session_dbname


def test_local_serial_run_reuses_the_configured_database():
    assert session_dbname("atc_test", None, None) is None


def test_local_xdist_worker_keeps_the_historical_name():
    assert session_dbname("atc_test", "gw2", None) == "atc_test_gw2"


def test_job_names_differ_per_job_and_are_stable():
    first = session_dbname("atc_test", "gw0", "/state/jobs/a")
    assert first == session_dbname("atc_test", "gw0", "/state/jobs/a")
    assert first != session_dbname("atc_test", "gw0", "/state/jobs/b")
    assert first.startswith("atc_test_j") and first.endswith("_gw0")


def test_serial_job_run_still_gets_its_own_database():
    name = session_dbname("atc_test", None, "/state/jobs/a")
    assert name is not None and name.startswith("atc_test_j")


def test_names_fit_postgres_identifier_limit():
    assert len(session_dbname("atc_test", "gw31", "/x" * 500)) <= 63


def test_missing_dbname_falls_back_to_atc_test():
    assert session_dbname(None, "gw1", None) == "atc_test_gw1"
