-- Durable, process-safe bookkeeping for bounded recovery of failed GitHub App
-- webhook deliveries. Payloads are deliberately absent: the list endpoint's
-- metadata is all the recovery loop may retain.
CREATE TABLE webhook_redeliveries (
    app TEXT NOT NULL CHECK (app IN ('atc', 'coder', 'reviewer')),
    delivery_guid TEXT NOT NULL,
    delivery_id BIGINT NOT NULL,
    event TEXT NOT NULL,
    original_delivered_at TIMESTAMPTZ NOT NULL,
    request_count INTEGER NOT NULL DEFAULT 0 CHECK (request_count BETWEEN 0 AND 3),
    last_request_at TIMESTAMPTZ,
    next_request_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'succeeded', 'processed', 'gave_up')),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (app, delivery_guid)
);
CREATE INDEX webhook_redeliveries_due_idx
    ON webhook_redeliveries (next_request_at)
    WHERE status = 'pending';
