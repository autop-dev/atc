-- Attribution must outlive a detached shadow (spec 061 FR-017/018).
-- No runner FK: deleting a runner must leave its leases to expire normally.
ALTER TABLE leases
    ADD COLUMN source_workspace_id UUID,
    ADD COLUMN source_runner_id UUID,
    ADD CONSTRAINT leases_source_pair_chk CHECK (
        (source_workspace_id IS NULL) = (source_runner_id IS NULL));

UPDATE leases l
   SET source_workspace_id = COALESCE(r.source_workspace_id, r.workspace_id),
       source_runner_id = COALESCE(r.source_runner_id, r.id)
  FROM runners r
 WHERE r.workspace_id = l.workspace_id AND r.id::text = l.runner_id;

CREATE INDEX leases_source_idx ON leases (source_workspace_id, source_runner_id);
