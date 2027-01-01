"""Idempotent platform identity bootstrap for a Solo plane."""

from __future__ import annotations

from typing import TYPE_CHECKING

from psycopg.types.json import Jsonb

if TYPE_CHECKING:
    from atc.services import Services

TENANT_ID = "00000000-0000-4000-8000-000000000105"
WORKSPACE_ID = "00000000-0000-4000-8000-000000000106"
LOCAL_USER_ID = -105
LOCAL_ACCOUNT_ID = -105
INSTALLATION_IDS = {"atc": -1051, "coder": -1052, "reviewer": -1053}
INSTALLATION_PERMISSIONS = {
    "atc": {
        "actions": "write",
        "administration": "write",
        "statuses": "write",
    },
    "coder": {},
    "reviewer": {},
}


class SoloDatabaseMismatch(RuntimeError):
    """The configured database already belongs to a non-Solo plane."""


def ensure(svc: Services) -> None:
    """Ensure the fixed local ownership and App coverage records exist."""
    with svc.database().transaction() as conn:
        if conn.execute(
            "SELECT 1 FROM tenants WHERE id <> %s LIMIT 1", (TENANT_ID,)
        ).fetchone():
            raise SoloDatabaseMismatch("database contains a non-Solo tenant")
        conn.execute(
            """
            INSERT INTO tenants (id, github_user_id, login, name)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET
                github_user_id = EXCLUDED.github_user_id,
                login = EXCLUDED.login,
                name = EXCLUDED.name,
                updated_at = CURRENT_TIMESTAMP
            WHERE (tenants.github_user_id, tenants.login, tenants.name)
               IS DISTINCT FROM (EXCLUDED.github_user_id, EXCLUDED.login, EXCLUDED.name)
            """,
            (TENANT_ID, LOCAL_USER_ID, svc.settings.solo_user, "Solo operator"),
        )
        conn.execute(
            """
            INSERT INTO workspaces (id, tenant_id, name, is_default)
            VALUES (%s, %s, %s, TRUE)
            ON CONFLICT (id) DO UPDATE SET
                tenant_id = EXCLUDED.tenant_id,
                is_default = TRUE,
                updated_at = CURRENT_TIMESTAMP
            WHERE (workspaces.tenant_id, workspaces.is_default)
               IS DISTINCT FROM (EXCLUDED.tenant_id, TRUE)
            """,
            (WORKSPACE_ID, TENANT_ID, "Solo"),
        )
        conn.execute(
            """
            INSERT INTO github_accounts (id, login, type)
            VALUES (%s, 'local', 'Organization')
            ON CONFLICT (id) DO UPDATE SET
                login = EXCLUDED.login,
                type = EXCLUDED.type,
                updated_at = CURRENT_TIMESTAMP
            WHERE (github_accounts.login, github_accounts.type)
               IS DISTINCT FROM (EXCLUDED.login, EXCLUDED.type)
            """,
            (LOCAL_ACCOUNT_ID,),
        )
        for app, installation_id in INSTALLATION_IDS.items():
            conn.execute(
                """
                INSERT INTO app_installations
                    (installation_id, app, account_id, repository_selection, status,
                     permissions)
                VALUES (%s, %s, %s, 'all', 'active', %s)
                ON CONFLICT (installation_id) DO UPDATE SET
                    app = EXCLUDED.app,
                    account_id = EXCLUDED.account_id,
                    repository_selection = 'all',
                    status = 'active',
                    status_reason = NULL,
                    permissions = EXCLUDED.permissions,
                    updated_at = CURRENT_TIMESTAMP
                WHERE (app_installations.app, app_installations.account_id,
                       app_installations.repository_selection, app_installations.status,
                       app_installations.status_reason, app_installations.permissions)
                   IS DISTINCT FROM (EXCLUDED.app, EXCLUDED.account_id,
                       EXCLUDED.repository_selection, EXCLUDED.status,
                       NULL, EXCLUDED.permissions)
                """,
                (
                    installation_id,
                    app,
                    LOCAL_ACCOUNT_ID,
                    Jsonb(INSTALLATION_PERMISSIONS[app]),
                ),
            )
        conn.execute(
            """
            INSERT INTO workspace_orgs (workspace_id, account_id, role)
            VALUES (%s, %s, 'admin')
            ON CONFLICT (workspace_id, account_id) DO UPDATE SET
                role = 'admin', verified_at = CURRENT_TIMESTAMP
            WHERE workspace_orgs.role <> 'admin'
            """,
            (WORKSPACE_ID, LOCAL_ACCOUNT_ID),
        )
