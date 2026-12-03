-- A repository the organisation no longer holds (spec 032 US2, FR-008).
--
-- An installation that selects all repositories covers every repository of
-- its organisation, so the coverage rule trusted `github_repos.account_id`
-- for it. A deleted or transferred repository whose delivery was lost kept
-- that binding and stayed covered. The sweep's coverage refresh re-reads
-- each all-repositories installation's full listing from GitHub; a
-- repository bound to the organisation that the listing omits is recorded
-- absent here and is not covered. Any later listing or transfer that names
-- the repository clears it. Nullable and not backfilled: NULL is "present
-- as far as the plane knows", the behaviour before this column.
-- A catalog-only change; no existing row is rewritten.

ALTER TABLE github_repos ADD COLUMN absent_since TIMESTAMPTZ;
