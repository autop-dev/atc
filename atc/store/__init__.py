"""Tenant-scoped persistence.

* `IdentityStore` — tenants, workspaces, sessions, OAuth nonces, audit log.
* `intake` — GitHub accounts/installations/repos/deliveries (platform scope,
  caller-owned transaction; decision D20).
* `WorkspaceStore` — organisations, coverage, projects, bound to one workspace.
* `JobStore` — jobs/attempts/leases/locks/events, bound to one workspace.
"""

from atc.store.identity import IdentityStore
from atc.store.jobs import JobStore, prune_event_details
from atc.store.workspace import WorkspaceStore

__all__ = ["IdentityStore", "JobStore", "WorkspaceStore", "prune_event_details"]
