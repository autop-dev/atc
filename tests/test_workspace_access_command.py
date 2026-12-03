"""Control spec 047 US2: bounded operator workspace Viewer commands."""

from __future__ import annotations

import json
import pathlib
import socket

import pytest

from atc.store.identity import IdentityStore
from atc.store.workspace_access import WorkspaceAccessStore
from scripts import workspace_access
from tests import factories
from tests.conftest import requires_db

pytestmark = requires_db

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _arguments(command, workspace, target_id=43, owner_id=42, *extra):
    return [
        command,
        "--workspace-id",
        workspace.id,
        "--github-user-id",
        str(target_id),
        "--owner-github-user-id",
        str(owner_id),
        *extra,
    ]


def _invoke(monkeypatch, capsys, migrated_url, arguments):
    monkeypatch.setenv("ATC_DATABASE_URL", migrated_url)
    code = workspace_access.main(arguments)
    captured = capsys.readouterr()
    payload = json.loads(captured.out) if captured.out else None
    return code, payload, captured.err


def _audit_rows(db):
    with db.transaction() as conn:
        return conn.execute(
            "SELECT action, workspace_id, detail FROM audit_log "
            "WHERE action LIKE 'workspace.viewer.%%' ORDER BY id"
        ).fetchall()


def _state(db, workspace_id):
    with db.transaction() as conn:
        membership = conn.execute(
            "SELECT workspace_id, tenant_id FROM workspace_viewers ORDER BY tenant_id"
        ).fetchall()
        audits = conn.execute(
            "SELECT action, workspace_id, detail FROM audit_log "
            "WHERE action LIKE 'workspace.viewer.%%' ORDER BY id"
        ).fetchall()
        tenants = conn.execute("SELECT count(*) AS n FROM tenants").fetchone()["n"]
        waitlist = conn.execute("SELECT count(*) AS n FROM waitlist").fetchone()["n"]
        owner = conn.execute(
            "SELECT tenant_id FROM workspaces WHERE id = %s", (workspace_id,)
        ).fetchone()
    return membership, audits, tenants, waitlist, str(owner["tenant_id"])


def test_grant_verified_existing_identity(db, migrated_url, monkeypatch, capsys):
    owner, workspace = factories.tenant(db, "owner", 42)
    target, _ = factories.tenant(db, "target-current-login", 43)
    operator = "alpha-operator"
    reason = "Owner approved dashboard access"

    code, output, error = _invoke(
        monkeypatch,
        capsys,
        migrated_url,
        _arguments(
            "grant",
            workspace,
            43,
            42,
            "--operator",
            operator,
            "--reason",
            reason,
        ),
    )

    assert code == 0
    assert error == ""
    assert output == {
        "workspace_id": workspace.id,
        "workspace_name": workspace.name,
        "target_login": "target-current-login",
        "target_github_user_id": 43,
        "state": "viewer",
        "result": "changed",
    }
    rendered = json.dumps(output)
    assert "postgresql" not in rendered
    assert operator not in rendered
    assert reason not in rendered
    access = WorkspaceAccessStore(db).workspace(target.id, workspace.id)
    assert access and access.role == "viewer"
    rows = _audit_rows(db)
    assert len(rows) == 1
    assert rows[0]["action"] == "workspace.viewer.granted"
    assert str(rows[0]["workspace_id"]) == workspace.id
    assert rows[0]["detail"] == {
        "operator": operator,
        "reason": reason,
        "target_github_user_id": 43,
        "target_tenant_id": target.id,
        "owner_github_user_id": 42,
    }
    assert _state(db, workspace.id)[-1] == owner.id


def test_repeat_grant_revoke_idempotence(db, migrated_url, monkeypatch, capsys):
    _, workspace = factories.tenant(db, "owner", 42)
    target, _ = factories.tenant(db, "target", 43)
    access = WorkspaceAccessStore(db)

    def change(command, reason):
        return _invoke(
            monkeypatch,
            capsys,
            migrated_url,
            _arguments(
                command,
                workspace,
                43,
                42,
                "--operator",
                "acceptance-test",
                "--reason",
                reason,
            ),
        )

    assert change("grant", "initial grant")[1]["result"] == "changed"
    assert change("grant", "repeat grant")[1]["result"] == "unchanged"
    assert access.workspace(target.id, workspace.id).role == "viewer"
    assert [row["action"] for row in _audit_rows(db)] == ["workspace.viewer.granted"]

    assert change("revoke", "approved revoke")[1]["result"] == "changed"
    assert access.workspace(target.id, workspace.id) is None
    assert change("revoke", "repeat revoke")[1]["result"] == "unchanged"
    assert access.workspace(target.id, workspace.id) is None
    assert [row["action"] for row in _audit_rows(db)] == [
        "workspace.viewer.granted",
        "workspace.viewer.revoked",
    ]


def test_invalid_command_has_no_effect(db, migrated_url, monkeypatch, capsys):
    owner, workspace = factories.tenant(db, "owner", 42)
    factories.tenant(db, "target", 43)
    factories.tenant(db, "other-owner", 44)
    IdentityStore(db).waitlist(github_user_id=999, login="waiting-target")
    initial = _state(db, workspace.id)
    real_getaddrinfo = socket.getaddrinfo

    def forbid_github(host, *args, **kwargs):
        assert host not in {"github.com", "api.github.com"}
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", forbid_github)

    rejected = [
        _arguments(
            "grant",
            workspace,
            999,
            42,
            "--operator",
            "operator",
            "--reason",
            "unknown target",
        ),
        _arguments(
            "grant",
            workspace,
            42,
            42,
            "--operator",
            "operator",
            "--reason",
            "owner as target",
        ),
        _arguments(
            "grant",
            workspace,
            43,
            44,
            "--operator",
            "operator",
            "--reason",
            "wrong owner",
        ),
    ]
    for arguments in rejected:
        code, output, error = _invoke(monkeypatch, capsys, migrated_url, arguments)
        assert code == 2
        assert output is None
        assert error.startswith("workspace_access: ")
        assert "postgresql" not in error
        assert _state(db, workspace.id) == initial

    malformed = [
        [
            "grant",
            "--workspace-id",
            "not-a-uuid",
            "--github-user-id",
            "43",
            "--owner-github-user-id",
            "42",
            "--operator",
            "operator",
            "--reason",
            "reason",
        ],
        _arguments(
            "grant",
            workspace,
            -1,
            42,
            "--operator",
            "operator",
            "--reason",
            "reason",
        ),
        _arguments("grant", workspace, 43, 42, "--operator", "operator"),
        _arguments(
            "grant",
            workspace,
            43,
            42,
            "--operator",
            "operator",
            "--reason",
            "   ",
        ),
        _arguments(
            "grant",
            workspace,
            43,
            42,
            "--operator",
            "operator\nname",
            "--reason",
            "reason",
        ),
        _arguments(
            "grant",
            workspace,
            43,
            42,
            "--operator",
            "\noperator",
            "--reason",
            "reason",
        ),
        _arguments(
            "grant",
            workspace,
            workspace_access.MAX_GITHUB_USER_ID + 1,
            42,
            "--operator",
            "operator",
            "--reason",
            "reason",
        ),
        _arguments(
            "grant",
            workspace,
            43,
            42,
            "--operator",
            "x" * 101,
            "--reason",
            "reason",
        ),
        _arguments(
            "grant",
            workspace,
            43,
            42,
            "--operator",
            "operator",
            "--reason",
            "x" * 501,
        ),
        [*_arguments("inspect", workspace), "--database-url", migrated_url],
        [*_arguments("inspect", workspace), "--token", "secret-canary"],
    ]
    monkeypatch.setenv("ATC_DATABASE_URL", migrated_url)
    for arguments in malformed:
        with pytest.raises(SystemExit) as raised:
            workspace_access.main(arguments)
        assert raised.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "secret-canary" not in captured.err
        assert migrated_url not in captured.err
        assert _state(db, workspace.id) == initial

    assert initial[-1] == owner.id


def test_inspect_read_only_and_help_prerequisites(
    db, migrated_url, monkeypatch, capsys
):
    _, workspace = factories.tenant(db, "owner", 42)
    target, _ = factories.tenant(db, "target-login", 43)
    before = _state(db, workspace.id)

    code, output, error = _invoke(
        monkeypatch,
        capsys,
        migrated_url,
        _arguments("inspect", workspace),
    )
    assert (code, error) == (0, "")
    assert output["target_login"] == "target-login"
    assert output["target_github_user_id"] == 43
    assert output["state"] == "absent"
    assert output["result"] == "read-only"
    assert _state(db, workspace.id) == before

    WorkspaceAccessStore(db).grant_viewer(
        workspace.id,
        target.id,
        owner_github_user_id=42,
        operator="fixture",
        reason="inspect active membership",
    )
    granted = _state(db, workspace.id)
    code, output, error = _invoke(
        monkeypatch,
        capsys,
        migrated_url,
        _arguments("inspect", workspace),
    )
    assert (code, error) == (0, "")
    assert output["state"] == "viewer"
    assert output["result"] == "read-only"
    assert _state(db, workspace.id) == granted

    with pytest.raises(SystemExit) as raised:
        workspace_access.main(["--help"])
    assert raised.value.code == 0
    help_text = capsys.readouterr().out
    normalized_help = " ".join(help_text.split())
    assert "owner approval" in normalized_help
    assert "numeric GitHub ids" in normalized_help
    assert "signup allowlist" in normalized_help
    assert "separate GitHub sign-in" in normalized_help
    assert "ATC_DATABASE_URL" in normalized_help
    assert "--database-url" not in normalized_help
    assert "--token" not in normalized_help

    runbook = (ROOT / "deploy" / "RUNBOOK.md").read_text()
    assert "Workspace Viewer access — RESTRICTED" in runbook
    assert "workspace owner's approval" in runbook
    assert "signup allowlist procedure above" in runbook
    assert "complete their own first GitHub sign-in" in runbook
    assert "deployment-owned" in runbook
    assert "For an accidental\nrevoke" in runbook
    assert "does not\nauthorize a live grant" in runbook
