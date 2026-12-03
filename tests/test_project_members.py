"""Control spec 061 US1: project membership and member access resolution."""

from __future__ import annotations

import concurrent.futures

import psycopg
import pytest

from atc.db import NotFound, Rejected
from atc.store import IdentityStore, WorkspaceStore
from atc.store.project_members import ProjectMemberStore
from atc.store.records import MemberProject
from atc.store.workspace_access import WorkspaceAccessStore
from tests import factories
from tests.conftest import requires_db

pytestmark = requires_db


def _project_setup(db):
    owner, workspace = factories.tenant(db, "owner", 42)
    repo = factories.repo(420, "acme/app")
    factories.linked_org(db, workspace.id, 420, "acme", [repo])
    first = factories.project(db, workspace.id, 420, [repo["id"]], slug="first")
    second = factories.project(db, workspace.id, 420, [repo["id"]], slug="second")
    return owner, workspace, first, second


def _audits(db) -> list[dict]:
    with db.transaction() as conn:
        return conn.execute(
            "SELECT tenant_id, action, detail FROM audit_log "
            "WHERE action LIKE 'project.member.%%' ORDER BY id"
        ).fetchall()


def test_member_role_resolution_and_owner_login(db):
    owner, workspace, first, _ = _project_setup(db)
    member, member_workspace = factories.tenant(db, "member", 43)
    stranger, stranger_workspace = factories.tenant(db, "stranger", 44)
    members = ProjectMemberStore(db, workspace.id)
    access = WorkspaceAccessStore(db)

    assert members.grant(first.id, member.id, actor_tenant_id=owner.id)

    owner_access = access.workspace(owner.id, workspace.id)
    member_access = access.workspace(member.id, workspace.id)
    assert owner_access is not None
    assert owner_access.role == "owner"
    assert owner_access.owner_login == "owner"
    assert owner_access.projects == ()
    assert member_access is not None
    assert member_access.role == "member"
    assert member_access.owner_login == "owner"
    assert member_access.projects == (
        MemberProject(project_id=first.id, account_id=first.account_id),
    )
    assert access.workspace(stranger.id, workspace.id) is None
    assert [
        (item.workspace.id, item.role) for item in access.workspaces(member.id)
    ] == [
        (member_workspace.id, "owner"),
        (workspace.id, "member"),
    ]

    identity = IdentityStore(db)
    assert [item.id for item in identity.workspaces(owner.id)] == [workspace.id]
    assert [item.id for item in identity.workspaces(member.id)] == [member_workspace.id]
    assert [item.id for item in identity.workspaces(stranger.id)] == [
        stranger_workspace.id
    ]


def test_member_grant_revoke_atomic_audit_and_idempotence(db):
    owner, workspace, project, _ = _project_setup(db)
    member, _ = factories.tenant(db, "member", 43)
    members = ProjectMemberStore(db, workspace.id)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        changed = list(
            pool.map(
                lambda _: members.grant(
                    project.id, member.id, actor_tenant_id=owner.id
                ),
                range(2),
            )
        )
    assert sorted(changed) == [False, True]
    assert not members.grant(project.id, member.id, actor_tenant_id=owner.id)
    assert len(members.members(project.id)) == 1

    assert members.revoke(project.id, member.id, actor_tenant_id=owner.id)
    assert not members.revoke(project.id, member.id, actor_tenant_id=owner.id)
    assert members.grant(project.id, member.id, actor_tenant_id=owner.id)
    assert members.revoke(project.id, member.id, actor_tenant_id=owner.id)

    before = _audits(db)
    assert [row["action"] for row in before] == [
        "project.member.granted",
        "project.member.revoked",
        "project.member.granted",
        "project.member.revoked",
    ]
    assert all(str(row["tenant_id"]) == owner.id for row in before)
    assert before[0]["detail"] == {
        "project_id": project.id,
        "target_tenant_id": member.id,
        "target_github_user_id": 43,
        "actor_tenant_id": owner.id,
    }

    db.execute(
        """
        CREATE FUNCTION reject_member_audit() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'forced member audit failure'; END $$
        """
    )
    db.execute(
        "CREATE TRIGGER reject_member_audit BEFORE INSERT ON audit_log "
        "FOR EACH ROW WHEN (NEW.action = 'project.member.granted') "
        "EXECUTE FUNCTION reject_member_audit()"
    )
    try:
        with pytest.raises(psycopg.errors.RaiseException, match="forced member audit"):
            members.grant(project.id, member.id, actor_tenant_id=owner.id)
    finally:
        db.execute("DROP TRIGGER reject_member_audit ON audit_log")
        db.execute("DROP FUNCTION reject_member_audit()")
    assert members.members(project.id) == []
    assert _audits(db) == before


def test_owner_viewer_and_member_grants_are_mutually_refused(db):
    owner, workspace, project, _ = _project_setup(db)
    viewer, _ = factories.tenant(db, "viewer", 43)
    stranger, _ = factories.tenant(db, "stranger", 44)
    foreign_owner, foreign_workspace = factories.tenant(db, "foreign", 45)
    foreign_repo = factories.repo(450, "foreign/app")
    factories.linked_org(db, foreign_workspace.id, 450, "foreign", [foreign_repo])
    foreign_project = factories.project(
        db, foreign_workspace.id, 450, [foreign_repo["id"]]
    )
    access = WorkspaceAccessStore(db)
    members = ProjectMemberStore(db, workspace.id)
    assert access.grant_viewer(
        workspace.id,
        viewer.id,
        owner_github_user_id=42,
        operator="acceptance-test",
        reason="read only",
    )

    with pytest.raises(Rejected, match="owner is always"):
        members.grant(project.id, owner.id, actor_tenant_id=owner.id)
    with pytest.raises(Rejected, match="remove Viewer"):
        members.grant(project.id, viewer.id, actor_tenant_id=owner.id)
    with pytest.raises(NotFound, match="project"):
        members.grant(foreign_project.id, stranger.id, actor_tenant_id=owner.id)
    with pytest.raises(NotFound, match="project"):
        members.members(foreign_project.id)
    assert members.grant(project.id, stranger.id, actor_tenant_id=owner.id)
    with pytest.raises(Rejected, match="project member"):
        access.grant_viewer(
            workspace.id,
            stranger.id,
            owner_github_user_id=42,
            operator="acceptance-test",
            reason="must refuse member",
        )

    assert [row["tenant_id"] for row in members.members(project.id)] == [stranger.id]
    assert [row["action"] for row in _audits(db)] == ["project.member.granted"]
    assert IdentityStore(db).workspaces(foreign_owner.id) == [foreign_workspace]


def test_rename_delete_cascade_and_viewer_unchanged(db):
    owner, workspace, first, second = _project_setup(db)
    renamed_member, renamed_workspace = factories.tenant(db, "member", 43)
    deleted_project_member, deleted_project_workspace = factories.tenant(
        db, "project-member", 44
    )
    surviving_member, surviving_workspace = factories.tenant(db, "survivor", 45)
    viewer, viewer_workspace = factories.tenant(db, "viewer", 46)
    members = ProjectMemberStore(db, workspace.id)
    access = WorkspaceAccessStore(db)
    assert members.grant(first.id, renamed_member.id, actor_tenant_id=owner.id)
    assert members.grant(second.id, deleted_project_member.id, actor_tenant_id=owner.id)
    assert access.grant_viewer(
        workspace.id,
        viewer.id,
        owner_github_user_id=42,
        operator="acceptance-test",
        reason="regression",
    )

    renamed, same_workspace = IdentityStore(db).upsert_tenant(
        github_user_id=43, login="member-renamed"
    )
    assert renamed.id == renamed_member.id
    assert same_workspace.id == renamed_workspace.id
    assert members.members(first.id)[0]["login"] == "member-renamed"
    assert access.workspace(renamed.id, workspace.id).role == "member"
    assert access.workspace(viewer.id, workspace.id).role == "viewer"
    assert access.workspace(viewer.id, workspace.id).owner_login == "owner"

    IdentityStore(db).delete_tenant(renamed.id)
    assert members.members(first.id) == []
    assert WorkspaceStore(db, workspace.id).workspace() == workspace
    assert IdentityStore(db).workspace_for_tenant(viewer.id, viewer_workspace.id)

    WorkspaceStore(db, workspace.id).delete_project(second.id)
    with db.transaction() as conn:
        remaining = conn.execute(
            "SELECT count(*) AS n FROM project_members "
            "WHERE workspace_id = %s AND project_id = %s",
            (workspace.id, second.id),
        ).fetchone()["n"]
    assert remaining == 0
    assert IdentityStore(db).workspace_for_tenant(
        deleted_project_member.id, deleted_project_workspace.id
    )

    assert members.grant(first.id, surviving_member.id, actor_tenant_id=owner.id)
    IdentityStore(db).delete_tenant(owner.id)
    assert access.workspace(surviving_member.id, workspace.id) is None
    assert IdentityStore(db).workspace_for_tenant(
        surviving_member.id, surviving_workspace.id
    )
    assert IdentityStore(db).workspace_for_tenant(viewer.id, viewer_workspace.id)
