-- Plane facts (control spec 028 US3).
--
-- A platform-scope cache of facts the plane learns from outside any tenant,
-- one row per key: `runner_release` holds the latest published autop-runner
-- version from the package index (`{"version": "<v>"}`) and `updated_at` the
-- time of the last successful check. No workspace column: nothing here is
-- tenant data, and a failed check leaves the row as it was.

CREATE TABLE plane_facts (
    key TEXT PRIMARY KEY,
    payload JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
