-- Attempt execution end (control spec 004, US1).
--
-- `attempts.updated_at` moves on every later update of the row, so it cannot
-- say when execution stopped. `execution_ended_at` is written once, in the
-- statement that takes the attempt out of an active state: a runner finish or
-- `complete_attempt` at that moment, a lease expiry at the lease's expiry time
-- (not the later sweep). Nullable and not backfilled: an active attempt has
-- none, and an attempt that ended before this column reads `updated_at`.
-- A catalog-only change; no existing row is rewritten.

ALTER TABLE attempts ADD COLUMN execution_ended_at TIMESTAMPTZ;
