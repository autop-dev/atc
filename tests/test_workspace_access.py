"""Control spec 047 US1: durable Viewer membership keeps ownership unchanged."""

from __future__ import annotations

import concurrent.futures

import psycopg
import pytest

from atc.db import NotFound, Rejected
from atc.store import IdentityStore, WorkspaceStore
from atc.store.workspace_access import WorkspaceAccessStore
from tests import factories
from tests.conftest import requires_db

pytestmark = requires_db


def _audits(db) -> list[dict]:
    with db.transaction() as conn:
        return conn.execute(
            "SELECT action, detail FROM audit_log "
            "WHERE action LIKE 'workspace.viewer.%%' ORDER BY id"
        ).fetchall()


def _grant(store, workspace, target, *, owner_id=42, reason="share") -> bool:
    return store.grant_viewer(
        workspace.id,
        target.id,
        owner_github_user_id=owner_id,
        operator="acceptance-test",
        reason=reason,
    )


def test_owner_viewer_and_foreign_scope(db):
    owner, workspace = factories.tenant(db, "owner", 42)
    viewer, viewer_workspace = factories.tenant(db, "viewer", 43)
    stranger, _ = factories.tenant(db, "stranger", 44)
    repo = factories.repo(420, "acme/app")
    factories.linked_org(db, workspace.id, 42, "acme", [repo])
    project = factories.project(db, workspace.id, 42, [repo["id"]])
    access = WorkspaceAccessStore(db)

    assert _grant(access, workspace, viewer) is True
    owner_access = access.workspace(owner.id, workspace.id)
    viewer_access = access.workspace(viewer.id, workspace.id)
    assert owner_access and owner_access.role == "owner"
    assert owner_access.workspace == workspace
    assert viewer_access and viewer_access.role == "viewer"
    assert viewer_access.workspace.id == workspace.id
    assert viewer_access.workspace.is_default is False
    assert [a.workspace.id for a in access.workspaces(viewer.id)] == [
        viewer_workspace.id,
        workspace.id,
    ]
    assert access.workspace(stranger.id, workspace.id) is None
    assert access.workspace(viewer.id, "not-a-workspace") is None

    with db.transaction() as conn:
        stored_workspace = conn.execute(
            "SELECT tenant_id FROM workspaces WHERE id = %s", (workspace.id,)
        ).fetchone()
        stored_project = conn.execute(
            "SELECT workspace_id FROM projects WHERE id = %s", (project.id,)
        ).fetchone()
    assert str(stored_workspace["tenant_id"]) == owner.id
    assert str(stored_project["workspace_id"]) == workspace.id
    with pytest.raises(Rejected, match="owner cannot"):
        _grant(access, workspace, owner)
    with pytest.raises(Rejected, match="owner cannot"):
        access.grant_viewer(
            workspace.id,
            "{" + owner.id.upper() + "}",
            owner_github_user_id=42,
            operator="acceptance-test",
            reason="alternate UUID spelling",
        )
    assert len(_audits(db)) == 1


def test_membership_concurrency_and_atomic_audit(db):
    _, workspace = factories.tenant(db, "owner", 42)
    viewer, _ = factories.tenant(db, "viewer", 43)
    access = WorkspaceAccessStore(db)

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        changed = list(pool.map(lambda _: _grant(access, workspace, viewer), range(24)))
    assert changed.count(True) == 1
    assert changed.count(False) == 23
    with db.transaction() as conn:
        assert (
            conn.execute("SELECT count(*) AS n FROM workspace_viewers").fetchone()["n"]
            == 1
        )
    audits = _audits(db)
    assert [row["action"] for row in audits] == ["workspace.viewer.granted"]
    assert audits[0]["detail"] == {
        "operator": "acceptance-test",
        "reason": "share",
        "target_github_user_id": 43,
        "target_tenant_id": viewer.id,
        "owner_github_user_id": 42,
    }

    assert access.revoke_viewer(
        workspace.id,
        viewer.id,
        owner_github_user_id=42,
        operator="acceptance-test",
        reason="remove",
    )
    assert not access.revoke_viewer(
        workspace.id,
        viewer.id,
        owner_github_user_id=42,
        operator="acceptance-test",
        reason="duplicate",
    )
    assert _grant(access, workspace, viewer, reason="restore")
    assert [row["action"] for row in _audits(db)] == [
        "workspace.viewer.granted",
        "workspace.viewer.revoked",
        "workspace.viewer.granted",
    ]

    access.revoke_viewer(
        workspace.id,
        viewer.id,
        owner_github_user_id=42,
        operator="acceptance-test",
        reason="prepare rollback",
    )
    db.execute(
        """
        CREATE FUNCTION reject_viewer_audit() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'forced audit failure'; END $$
        """
    )
    db.execute(
        "CREATE TRIGGER reject_viewer_audit BEFORE INSERT ON audit_log "
        "FOR EACH ROW WHEN (NEW.action = 'workspace.viewer.granted') "
        "EXECUTE FUNCTION reject_viewer_audit()"
    )
    try:
        with pytest.raises(psycopg.errors.RaiseException, match="forced audit failure"):
            _grant(access, workspace, viewer, reason="must roll back")
    finally:
        db.execute("DROP TRIGGER reject_viewer_audit ON audit_log")
        db.execute("DROP FUNCTION reject_viewer_audit()")
    assert access.workspace(viewer.id, workspace.id) is None
    assert [row["action"] for row in _audits(db)] == [
        "workspace.viewer.granted",
        "workspace.viewer.revoked",
        "workspace.viewer.granted",
        "workspace.viewer.revoked",
    ]


def test_rename_and_account_delete_boundaries(db):
    owner, workspace = factories.tenant(db, "owner", 42)
    viewer, viewer_workspace = factories.tenant(db, "viewer", 43)
    access = WorkspaceAccessStore(db)
    assert _grant(access, workspace, viewer)

    renamed, same_workspace = IdentityStore(db).upsert_tenant(
        github_user_id=43, login="viewer-renamed"
    )
    assert renamed.id == viewer.id
    assert same_workspace.id == viewer_workspace.id
    assert access.workspace(renamed.id, workspace.id).role == "viewer"

    IdentityStore(db).delete_tenant(viewer.id)
    assert access.workspace(viewer.id, workspace.id) is None
    assert IdentityStore(db).workspace_for_tenant(owner.id, workspace.id) == workspace
    with db.transaction() as conn:
        assert (
            conn.execute("SELECT count(*) AS n FROM workspace_viewers").fetchone()["n"]
            == 0
        )

    replacement, _ = factories.tenant(db, "replacement", 44)
    assert _grant(access, workspace, replacement)
    IdentityStore(db).delete_tenant(owner.id)
    assert access.workspace(replacement.id, workspace.id) is None
    with db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM workspaces WHERE id = %s", (workspace.id,)
            ).fetchone()["n"]
            == 0
        )


def test_owned_enumeration_and_linking_unchanged(api, db):
    owner, shared = factories.tenant(db, "owner", 42)
    viewer, viewer_owned = factories.tenant(db, "viewer", 43)
    unrelated, unrelated_owned = factories.tenant(db, "unrelated", 44)
    access = WorkspaceAccessStore(db)
    assert _grant(access, shared, viewer)

    identity = IdentityStore(db)
    assert [w.id for w in identity.workspaces(owner.id)] == [shared.id]
    assert [w.id for w in identity.workspaces(viewer.id)] == [viewer_owned.id]
    assert [w.id for w in identity.workspaces(unrelated.id)] == [unrelated_owned.id]
    assert identity.workspace_for_tenant(viewer.id, shared.id) is None
    assert identity.workspace_for_tenant(unrelated.id, shared.id) is None
    assert identity.workspace_for_tenant(viewer.id, "invalid") is None
    assert access.workspace(unrelated.id, shared.id) is None

    org = {"id": 700, "login": "viewers-org", "type": "Organization"}
    repo = {"id": 7001, "full_name": "viewers-org/app", "private": True}
    api.fake.add_user("viewer", 43)
    api.fake.set_role("viewers-org", "viewer", "admin")
    api.install_all(7100, org, [repo], sender={"id": 43, "login": "viewer"})
    # Main requires an explicit Owner choice; neither intake nor OAuth links
    # the installer's organisations into an owned or shared workspace.
    assert WorkspaceStore(db, viewer_owned.id).orgs() == []
    assert WorkspaceStore(db, shared.id).orgs() == []
    assert WorkspaceStore(db, unrelated_owned.id).orgs() == []

    signed_in = api.sign_in("viewer", link_orgs=False)
    assert signed_in.workspace_id == viewer_owned.id
    assert WorkspaceStore(db, viewer_owned.id).orgs() == []
    assert (
        signed_in.post(f"/api/v1/workspaces/{shared.id}/orgs/700/link").status_code
        == 403
    )
    assert signed_in.post(signed_in.ws("/orgs/700/link")).status_code == 201
    assert [o.account_id for o in WorkspaceStore(db, viewer_owned.id).orgs()] == [700]
    assert WorkspaceStore(db, shared.id).orgs() == []
    assert WorkspaceStore(db, unrelated_owned.id).orgs() == []

    with pytest.raises(NotFound):
        access.grant_viewer(
            "invalid",
            viewer.id,
            owner_github_user_id=42,
            operator="acceptance-test",
            reason="invalid scope",
        )
    with pytest.raises(Rejected, match="owner does not match"):
        _grant(access, shared, viewer, owner_id=999)
    assert len(_audits(db)) == 1
