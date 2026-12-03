"""Organisation repository creation as Autop ATC (spec 032 US3).

The control repository `<slug>-autopilot` is created with an installation
token narrowed to `CREATE_PERMISSIONS` and minted `fresh`: it is never cached,
so no later read borrows *Administration: write*, and nothing keeps it after
the call returns (GitHub expires it within the hour). GitHub keeps an
installation on its old permission set until an owner accepts a change, so
the caller offers creation only where the stored installation permissions
already include it.

Nothing from the response is logged here; a failure surfaces as `GitHubError`,
whose message names the status and the endpoint template only.
"""

from __future__ import annotations

from typing import Any

from atc.db import Conflict
from atc.github.apps import GitHubApps
from atc.github.client import GitHubClient, GitHubError

CREATE_PERMISSIONS = {"administration": "write", "metadata": "read"}
CONTROL_DESCRIPTION = "Autop control repository: specs, decisions and playbook"


def create_org_repo(
    apps: GitHubApps,
    client: GitHubClient,
    installation_id: int,
    org_login: str,
    name: str,
) -> dict[str, Any]:
    """Create `org_login/name` private with a default branch; an existing name
    is a `Conflict` naming the repository."""
    token = (
        apps["atc"]
        .installation_token(installation_id, permissions=CREATE_PERMISSIONS, fresh=True)
        .token
    )
    try:
        response = client.request(
            "POST",
            f"/orgs/{org_login}/repos",
            what="POST /orgs/{org}/repos",
            bearer=token,
            json={
                "name": name,
                "private": True,
                "auto_init": True,
                "description": CONTROL_DESCRIPTION,
            },
            ok=(201,),
        )
    except GitHubError as exc:
        if exc.status == 422:
            raise Conflict(
                f"{org_login}/{name} already exists; share it with the three Autop Apps"
            ) from exc
        raise
    return response.json()
