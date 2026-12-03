-- Runner control (control spec 028 US1, protocol 20).
--
-- A protocol-20 runner reports at registration whether it runs in a
-- container (`execution`) and whether its host helper is installed
-- (`helper`); an older runner stores NULL and FALSE. `control` is the one
-- audited control request on the runner (upgrade or restart, safe or force,
-- and its state), NULL when there is none. Nullable or defaulted columns
-- only; no existing row is rewritten.

ALTER TABLE runners
    ADD COLUMN execution TEXT,
    ADD COLUMN helper BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN control JSONB;
