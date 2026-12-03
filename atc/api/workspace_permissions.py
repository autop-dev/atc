"""Central console route policy for explicit workspace access roles."""

from __future__ import annotations

_WORKSPACE = "/api/v1/workspaces/{workspace_id}"

# Match FastAPI's resolved route template, never user-controlled path text. A new
# workspace route is Owner-only until it is intentionally added here and tested.
VIEWER_DASHBOARD_GET_ROUTES = frozenset(
    {
        _WORKSPACE,
        f"{_WORKSPACE}/orgs",
        f"{_WORKSPACE}/orgs/{{org_id}}",
        f"{_WORKSPACE}/orgs/{{org_id}}/repos",
        f"{_WORKSPACE}/projects",
        f"{_WORKSPACE}/projects/{{project_id}}",
        f"{_WORKSPACE}/projects/{{project_id}}/routing",
        f"{_WORKSPACE}/projects/{{project_id}}/board",
        f"{_WORKSPACE}/projects/{{project_id}}/board/health",
        f"{_WORKSPACE}/projects/{{project_id}}/queue",
        f"{_WORKSPACE}/projects/{{project_id}}/pulls",
        f"{_WORKSPACE}/projects/{{project_id}}/sweeps",
        f"{_WORKSPACE}/runners",
        f"{_WORKSPACE}/runners/{{runner_id}}",
        f"{_WORKSPACE}/jobs",
        f"{_WORKSPACE}/jobs/{{job_id}}",
        f"{_WORKSPACE}/jobs/{{job_id}}/events",
        f"{_WORKSPACE}/jobs/{{job_id}}/events/stream",
        f"{_WORKSPACE}/sweeps",
        f"{_WORKSPACE}/escalations",
    }
)

_PROJECT = f"{_WORKSPACE}/projects/{{project_id}}"
_JOB = f"{_WORKSPACE}/jobs/{{job_id}}"
_AUTHORING = f"{_PROJECT}/authoring"
_SESSION = f"{_AUTHORING}/{{session_id}}"

# A member has the owner's authority only on their projects. Path identifiers
# are bound to those projects by `workspace_scope`; list routes apply the same
# set as a query filter.
MEMBER_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", _WORKSPACE),
        ("GET", f"{_WORKSPACE}/projects"),
        ("GET", _PROJECT),
        ("PATCH", _PROJECT),
        ("GET", f"{_PROJECT}/routing"),
        ("GET", f"{_PROJECT}/sweeps"),
        ("GET", f"{_PROJECT}/queue"),
        ("GET", f"{_PROJECT}/pulls"),
        ("GET", f"{_PROJECT}/board"),
        ("GET", f"{_PROJECT}/board/health"),
        ("GET", f"{_PROJECT}/setup-facts"),
        ("GET", f"{_PROJECT}/runners"),
        ("POST", f"{_PROJECT}/runners"),
        ("DELETE", f"{_PROJECT}/runners/{{runner_id}}"),
        ("POST", f"{_PROJECT}/sweep"),
        ("POST", f"{_PROJECT}/board/repair"),
        ("POST", f"{_PROJECT}/jobs"),
        ("GET", _AUTHORING),
        ("POST", _AUTHORING),
        ("GET", _SESSION),
        ("DELETE", _SESSION),
        ("POST", f"{_SESSION}/messages"),
        ("POST", f"{_SESSION}/retry"),
        ("POST", f"{_SESSION}/cancel"),
        ("POST", f"{_SESSION}/close"),
        ("POST", f"{_SESSION}/confirm"),
        ("POST", f"{_SESSION}/discard"),
        ("GET", f"{_WORKSPACE}/jobs"),
        ("GET", f"{_WORKSPACE}/escalations"),
        ("GET", f"{_WORKSPACE}/sweeps"),
        ("GET", _JOB),
        ("GET", f"{_JOB}/events"),
        ("GET", f"{_JOB}/events/stream"),
        ("POST", f"{_JOB}/rerun"),
        ("POST", f"{_JOB}/cancel"),
        ("GET", f"{_WORKSPACE}/orgs/{{org_id}}"),
        ("GET", f"{_WORKSPACE}/orgs/{{org_id}}/repos"),
    }
)


def viewer_dashboard_read_allowed(method: str, route_template: str | None) -> bool:
    """Return whether a Viewer may use this already-resolved console route."""
    return method in {"GET", "HEAD"} and route_template in VIEWER_DASHBOARD_GET_ROUTES


def member_route_allowed(method: str, route_template: str | None) -> bool:
    """Return whether a member may use this already-resolved console route."""
    if method == "HEAD":
        method = "GET"
    return (method, route_template) in MEMBER_ROUTES
