-- Retention scans only terminal recovery rows. Pending rows remain durable
-- until the recovery loop either observes success/intake or exhausts retries.
CREATE INDEX webhook_redeliveries_retention_idx
    ON webhook_redeliveries (updated_at)
    WHERE status <> 'pending';
