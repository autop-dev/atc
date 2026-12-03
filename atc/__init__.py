"""ATC — Autopilot Task Control, the multi-tenant control plane.

The package is deliberately split by responsibility (see the workspace
`AGENTS.md` and `specs/001-atc-platform/plan.md`):

- `settings`  — environment-driven configuration and the credential boundary
- `app`       — FastAPI application factory, health/readiness, routers
- `db`        — psycopg pool and SQL migrations                (phase 1)
- `store`     — typed, tenant-scoped persistence               (phase 1)
- `github`    — App JWTs, installation tokens, webhook checks  (phase 1)
- `auth`      — OAuth sign-in, sessions, CSRF/Origin policy    (phase 1)
- `api`       — /api/v1 (web), /api/runner/v1, /webhooks/github (phases 1-2)
- `flows`     — deterministic ports of the Autopilot core      (phase 4)

Nothing here ever clones a repository or launches a model: that is the
runner's job. The plane schedules, verifies, posts, and merges.
"""

__version__ = "0.0.1"
