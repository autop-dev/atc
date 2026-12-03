"""Store error taxonomy (from the core's state_store.py).

Every message here is written to be safe in an HTTP response or a log line: it
names the failure class, never a DSN, a host, or a row's contents.
"""

from __future__ import annotations


class StateStoreError(RuntimeError):
    """A durable-state operation could not complete safely."""


class StoreUnavailable(StateStoreError):
    """PostgreSQL cannot be reached; callers must fail closed."""


class SchemaMismatch(StateStoreError):
    """The database revision is not the revision this process supports."""


class Conflict(StateStoreError):
    """A transactional claim, lock, or unique name already has a current owner."""


class NotFound(StateStoreError):
    """No row with this id exists *in the caller's workspace*.

    Deliberately indistinguishable from "exists in another workspace": the API
    maps it to 404 so a probe learns nothing about other tenants (FR-007).
    """


class Rejected(StateStoreError):
    """The request names something the tenancy rules forbid (a repo outside the
    project's organisation, an uncovered repo, a personal account). The message
    is shown to the tenant, so it names the rule, never another tenant's data.
    """


class StaleLease(Conflict):
    """The caller's lease is not the current one: `superseded` (another attempt
    or epoch owns the job), `expired` (database time passed the deadline), or
    `terminal` (the attempt already ended differently). Deterministic, so a
    runner can stop without guessing (FR-011, FR-013)."""

    def __init__(self, reason: str):
        super().__init__(f"lease is {reason}")
        self.reason = reason


class SequenceGap(Conflict):
    """An event batch skipped sequence numbers; `expected` is the next one the
    plane will accept. Everything before the gap was stored (FR-014)."""

    def __init__(self, expected: int):
        super().__init__(f"expected event sequence {expected}")
        self.expected = expected
