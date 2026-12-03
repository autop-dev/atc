-- Attempt service information (control spec 004, US4).
--
-- The runner's cumulative service-information snapshot of the attempt
-- (models, token counts and cost per runtime launch), validated against the
-- contract's allowlist in `append_events` and replaced by each later valid
-- snapshot. Kept on the attempt, not in `job_events`, so it survives the
-- 500-event response window and retention pruning. Nullable and not
-- backfilled: NULL means the runner never reported one. A catalog-only
-- change; no existing row is rewritten.

ALTER TABLE attempts ADD COLUMN service_info JSONB;
