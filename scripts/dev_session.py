"""Seed a signed-in tenant into a *local, disposable* database for console work.

GitHub OAuth cannot complete against a local plane, so this does what the
callback would have done after a successful sign-in — upsert the tenant, link
an organisation whose three App installations "cover" a few repositories,
create a project on it — and creates a session. It prints the session cookie
name and value for the browser (or a Playwright context) to carry.

Refuses any database that is not on a loopback host: it writes identity rows
and a live session, which must never happen against a real deployment.

    ATC_DATABASE_URL=postgresql://atc:atc@127.0.0.1:5434/atc_e2e \\
      .venv/bin/python -m atc.db.migrate
    ATC_DATABASE_URL=… PYTHONPATH=. .venv/bin/python scripts/dev_session.py

Output (JSON on stdout): {"cookie": {"name", "value"}, "workspace_id",
"project_id"}. The session is valid for 12 hours.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse

from atc.auth import sessions
from atc.db import Conflict, Database
from atc.store import WorkspaceStore, intake
from atc.store.identity import IdentityStore

ORG = {"id": 990001, "login": "acme-local", "type": "Organization"}
REPOS = [
    {"id": 990101, "full_name": "acme-local/api", "private": True},
    {"id": 990102, "full_name": "acme-local/web", "private": True},
    {"id": 990103, "full_name": "acme-local/alpha-autopilot", "private": True},
]
UNCOVERED = {"id": 990104, "full_name": "acme-local/docs", "private": True}
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--login", default="dev-tenant")
    parser.add_argument("--ttl", type=int, default=12 * 3600)
    args = parser.parse_args()

    url = os.environ.get("ATC_DATABASE_URL", "")
    host = urllib.parse.urlparse(url).hostname
    if host not in LOOPBACK:
        print("dev_session: ATC_DATABASE_URL must point at a loopback host")
        return 2
    db = Database(url)
    db.open()
    try:
        identity = IdentityStore(db)
        tenant, workspace = identity.upsert_tenant(
            github_user_id=9_900_001, login=args.login, name="Local Developer"
        )
        with db.transaction() as conn:
            for offset, app in enumerate(("atc", "coder", "reviewer")):
                installation_id = 9_900_100 + offset
                intake.upsert_installation(
                    conn,
                    installation_id=installation_id,
                    app=app,
                    account=ORG,
                    repository_selection="selected",
                    permissions={},
                    events=[],
                    status="active",
                )
                repos = REPOS + ([UNCOVERED] if app != "coder" else [])
                intake.add_installation_repos(conn, installation_id, ORG["id"], repos)
        store = WorkspaceStore(db, workspace.id)
        store.link_org(ORG["id"], "admin")
        project = next((p for p in store.projects() if p.slug == "alpha"), None)
        if project is None:
            try:
                project = store.create_project(
                    name="Alpha (local)",
                    slug="alpha",
                    account_id=ORG["id"],
                    board_number=1,
                    board_node_id="PVT_local",
                    control_repo_id=REPOS[2]["id"],
                    repo_ids=[REPOS[0]["id"], REPOS[1]["id"]],
                    config={},
                )
            except Conflict:
                project = next(p for p in store.projects() if p.slug == "alpha")
        token = sessions.new_token()
        identity.create_session(sessions.token_hash(token), tenant.id, args.ttl)
    finally:
        db.close()
    json.dump(
        {
            "cookie": {"name": "atc_session", "value": token},
            "workspace_id": workspace.id,
            "project_id": project.id,
        },
        sys.stdout,
    )
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
