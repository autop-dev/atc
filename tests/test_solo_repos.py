from __future__ import annotations

import pytest

from atc.db import Conflict, Rejected
from atc.services import Services
from atc.settings import Settings
from atc.solo.bootstrap import (
    INSTALLATION_IDS,
    LOCAL_ACCOUNT_ID,
    WORKSPACE_ID,
    ensure,
)
from atc.solo.repos import register
from atc.store import WorkspaceStore, review_health


def _solo(clean_env, db):
    settings = Settings.from_env(
        {**clean_env, "ATC_PROFILE": "solo", "ATC_SOLO_USER": "operator"}
    )
    services = Services.build(settings, db=db)
    ensure(services)
    store = WorkspaceStore(db, WORKSPACE_ID)
    with db.transaction() as conn:
        control_id = -900
        conn.execute(
            "INSERT INTO github_repos "
            "(id, account_id, full_name, private, default_branch) "
            "VALUES (%s, %s, 'local/control', TRUE, 'main')",
            (control_id, LOCAL_ACCOUNT_ID),
        )
        for installation_id in INSTALLATION_IDS.values():
            conn.execute(
                "INSERT INTO installation_repos (installation_id, repo_id) "
                "VALUES (%s, %s)",
                (installation_id, control_id),
            )
    project = store.create_project(
        name="Solo project",
        slug="solo",
        account_id=LOCAL_ACCOUNT_ID,
        board_number=1,
        board_node_id="local-board",
        control_repo_id=control_id,
        repo_ids=[control_id],
        config={},
    )
    return services, store.workspace(), project


def test_register_creates_a_covered_project_repository(clean_env, db, tmp_path):
    services, workspace, project = _solo(clean_env, db)
    git_dir = tmp_path / "product.git"

    repo_id = register(
        services, workspace, project.id, "product.repo-1", str(git_dir), "trunk"
    )

    with db.transaction() as conn:
        repo = conn.execute(
            "SELECT account_id, full_name, private, default_branch "
            "FROM github_repos WHERE id = %s",
            (repo_id,),
        ).fetchone()
        forge = conn.execute(
            "SELECT git_dir, next_number FROM forge_repos WHERE repo_id = %s",
            (repo_id,),
        ).fetchone()
        installations = conn.execute(
            "SELECT installation_id FROM installation_repos WHERE repo_id = %s "
            "ORDER BY installation_id",
            (repo_id,),
        ).fetchall()
        projects = conn.execute(
            "SELECT workspace_id, project_id FROM project_repos WHERE repo_id = %s",
            (repo_id,),
        ).fetchall()

    assert repo == {
        "account_id": LOCAL_ACCOUNT_ID,
        "full_name": "local/product.repo-1",
        "private": True,
        "default_branch": "trunk",
    }
    assert forge == {"git_dir": str(git_dir), "next_number": 1}
    assert [row["installation_id"] for row in installations] == sorted(
        INSTALLATION_IDS.values()
    )
    assert [(str(row["workspace_id"]), str(row["project_id"])) for row in projects] == [
        (workspace.id, project.id)
    ]
    assert repo_id > 0
    assert repo_id in WorkspaceStore(db, workspace.id).project(project.id).repo_ids
    services.releases.close()


def test_register_refuses_duplicate_name_ignoring_case(clean_env, db, tmp_path):
    services, workspace, project = _solo(clean_env, db)
    register(
        services,
        workspace,
        project.id,
        "Product",
        str(tmp_path / "one.git"),
        "main",
    )

    for name in ("Product", "product"):
        with pytest.raises(Conflict, match="repository with this name"):
            register(
                services,
                workspace,
                project.id,
                name,
                str(tmp_path / f"{name}.git"),
                "main",
            )

    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT full_name FROM github_repos WHERE lower(full_name) = "
            "lower('local/product')"
        ).fetchall()
    assert rows == [{"full_name": "local/Product"}]
    services.releases.close()


def test_registered_repository_survives_review_runtime_recovery(
    clean_env, db, tmp_path
):
    services, workspace, project = _solo(clean_env, db)
    repo_id = register(
        services,
        workspace,
        project.id,
        "product",
        str(tmp_path / "product.git"),
        "main",
    )
    workspace_id = workspace.id
    project_id = project.id

    with db.transaction() as conn:
        for number in (11, 12, 13):
            review_health.record_fault(
                conn,
                workspace_id,
                project_id,
                "claude",
                {"repo_id": repo_id, "number": number},
                project_name=project.name,
                job_id=f"fault-{number}",
            )

    with db.transaction() as conn:
        health = review_health.state(conn, workspace_id, project_id, "claude")
        recovered = review_health.recover(
            conn, workspace_id, project_id, "claude", job_id="healthy-review"
        )

    expected = [{"repo_id": repo_id, "number": number} for number in (11, 12, 13)]
    assert health["unhealthy"] is True
    assert health["affected"] == expected
    assert recovered == expected
    services.releases.close()


@pytest.mark.parametrize("name", ["", "slash/name", "x" * 101])
def test_register_refuses_bad_names_and_relative_paths(clean_env, db, tmp_path, name):
    services, workspace, project = _solo(clean_env, db)
    with pytest.raises(Rejected, match="repository name"):
        register(services, workspace, project.id, name, str(tmp_path), "main")
    with pytest.raises(Rejected, match="must be absolute"):
        register(services, workspace, project.id, "valid", "relative.git", "main")
    services.releases.close()


def test_cloud_database_has_empty_forge_tables(db):
    with db.transaction() as conn:
        counts = {
            table: conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]
            for table in ("forge_repos", "forge_items", "forge_labels")
        }
    assert counts == {"forge_repos": 0, "forge_items": 0, "forge_labels": 0}
