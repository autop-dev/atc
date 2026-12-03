"""Runner control requests: the one audited upgrade or restart on a runner
(control spec 028 US1, protocol 20; plan.md shared contract A).

The record lives on `runners.control` (NULL when none). The runner learns of
a non-terminal one on its next claim (`offer`), its host helper polls
`GET /control` (`actionable`) and reports on `POST /control` (`report`), and a
registration at or above an upgrade's target, or after a running restart,
completes it (`complete_on_register`). A request is identified by its
`requested_at`: every view of it carries that, and a report naming another
request changes nothing. A protocol-20 report names none, so it is bound to
the request its sender was last handed and changes nothing before that: the
worker's `waiting` to the claim's offer (`deliver`), the helper's `started`
and outcomes to the offer (the worker's marker hands it on) or a helper's
`GET /control` read that is proof of it (`polled`). Each sender reports and
asks in one sequence, so only an exchange proving it finished the predecessor
rebinds it: a claim for the worker (it has left its wait), an outcome for the
helper, or its poll once the worker can leave it no predecessor's marker.
Until then a successor carries the helper's fence (`HELPER_STALE`, kept across
a dismissal), and the helper's unnamed reports are the predecessor's: a
replaced request's late report never moves its successor. Claims may overlap,
so the worker may hold a predecessor's offer after its successor was offered:
while that is possible (the predecessor was offered and the worker has not left
since, or a claim handed it out after it was replaced) the successor carries
the worker's fence (`WORKER_STALE`). The worker's unnamed `waiting` is then the
predecessor's and ends its wait, and the offer counts for neither sender until
a claim after that hands the request out again. The helper retries an
outcome whose answer it lost, so its last unnamed outcome (`HELPER_LAST`) is
carried to a successor too: a repeat of it is the predecessor's until the
helper says anything else or polls. The console requests one
(`validate_request`, `request`), cancels or dismisses it (`cancel_or_clear`),
and the timer fails a stuck one (`expire_all`, US4). Every state change writes
one `audit_log` row; a report or a delivery mark writes none. Every query is
scoped by the workspace and the runner the credential or session maps to,
except the timer's, which runs over every workspace.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from typing import Any

from psycopg.types.json import Jsonb

from atc.db import NotFound, Rejected
from atc.protocol import RUNNER_CONTROL
from atc.redact import redact_text
from atc.store.identity import valid_uuid

NON_TERMINAL = ("requested", "waiting", "running")
ACTIONS = ("upgrade", "restart")
MODES = ("safe", "force")
OUTCOMES = ("succeeded", "failed")
# Who hands a request to the sender of an unnamed report: the claim offers it
# to the worker (`waiting`), which leaves it in its marker for the helper;
# `GET /control` shows it to the helper (`started`, the outcomes).
OFFERED, POLLED = "offered", "polled"
# The helper's fence (FR-018): done once it says nothing more of a request (an
# outcome, or an answer it will not act on); stale on a successor until then.
HELPER_DONE, HELPER_STALE = "helper_done", "helper_stale"
# The helper's last unnamed outcome: the request it was about (None when that
# was a fenced predecessor's) and a digest of the report, never its text.
HELPER_LAST = "helper_last"
# The worker's fence (FR-018): done once it has left its wait (a terminal
# answer, or the registration that completes the request); stale while it may
# hold a predecessor's offer.
WORKER_DONE, WORKER_STALE = "worker_done", "worker_stale"
REASON_MAX = 500
REPORT_MAX = 2000  # the route's bound on a reason, redacted whole before the cut
UPGRADE_HINT = "update it on the machine with `autop runner setup --upgrade`"
DRAIN_REFUSED = "a request is in progress; cancel it first"
RUNNING_REFUSED = "the host helper is running the request; it finishes or rolls back"
# Seconds, against plane time only (the timer's clock and the plane-written
# `last_seen_at`, `requested_at`, `updated_at`); never a runner-supplied time.
TIMEOUTS = {
    "safe_requested": 600,
    "force_requested": 600,
    "waiting": 600,
    "running_upgrade": 2700,
    "running_restart": 600,
}
REASONS = {
    "safe_requested": "timed out: the runner stopped responding for 10 minutes",
    "force_requested": "timed out: the host helper did not start within 10 minutes"
    " — is `autop runner helper` running?",
    "waiting": "timed out: the host helper did not start within 10 minutes of the"
    " runner waiting — is `autop runner helper` running?",
    "running_upgrade": "timed out: no outcome was reported within 45 minutes"
    " — check the machine",
    "running_restart": "timed out: no outcome was reported within 10 minutes"
    " — check the machine",
}
_VERSION = re.compile(r"[0-9]+(\.[0-9]+)*")
_TAG_PREFIX = "autop-runner/"


def version_of(build_tag: str | None) -> str | None:
    """The `<v>` of `autop-runner/<v>` or `<v>`, or None when it is no
    dotted run of integers (never available, never offered)."""
    text = (build_tag or "").removeprefix(_TAG_PREFIX)
    return text if _VERSION.fullmatch(text) else None


def parse_version(text: str | None) -> tuple[int, ...] | None:
    version = version_of(text)
    return tuple(int(p) for p in version.split(".")) if version else None


def _below_target(build_tag: str | None, record: dict[str, Any]) -> bool | None:
    have, want = parse_version(build_tag), parse_version(record.get("target"))
    return None if have is None or want is None else have < want


def offer(
    runner: Any, claim_build_tag: str | None, protocol: int
) -> dict[str, Any] | None:
    """The claim reply's `control_requested`, or None to claim as usual."""
    record = runner.control
    if protocol < RUNNER_CONTROL or not record:
        return None
    if record.get("state") not in NON_TERMINAL:
        return None
    restart = record.get("action") == "restart"
    if not restart and not _below_target(claim_build_tag, record):
        return None
    return {
        "action": record["action"],
        "mode": record["mode"],
        "version": None if restart else record.get("target"),
        "requested_at": record.get("requested_at"),
    }


def deliver(conn: Any, workspace_id: str, runner_id: str, requested_at: str) -> None:
    """A claim handed the worker the request named `requested_at`: still the
    record, it is marked `OFFERED` (the worker now holds it). Replaced
    meanwhile, perhaps already offered by an overlapping claim (FR-018): the
    worker may wait, and its helper act, on this predecessor's offer, so the
    record (or a fence in its place) takes both fences. A delivery mark is no
    state change: no audit row."""
    record = _locked(conn, workspace_id, runner_id)
    if record is not None and record.get("requested_at") == requested_at:
        after = {k: v for k, v in record.items() if k != WORKER_DONE}
        after[OFFERED] = True
    else:
        after = (record or {}) | {WORKER_STALE: True, HELPER_STALE: True}
    if after != record:
        _mark(conn, workspace_id, runner_id, after)


def polled(
    conn: Any,
    workspace_id: str,
    runner_id: str,
    record: dict[str, Any] | None,
    ready: bool,
) -> None:
    """The helper's `GET /control` read of `record`, answered `ready`
    (actionable). It polls only between passes, after a pass's reports, so a
    retry of its last outcome is over (`HELPER_LAST` clears). The read proves
    which request the helper reports on next only when it acts on this answer
    (`ready`: the pass's `started` is this record's) or the record was offered
    past the worker's fence (the worker claimed after its predecessor, so it
    leaves no marker of that, and one it left was read in an earlier pass).
    Then the fence lifts and the helper's unnamed reports bind here
    (`POLLED`). Any other read proves nothing (FR-018): a worker still
    draining a cancelled predecessor may yet leave its marker, and the
    helper's `started` on that must not move this record. A record replaced
    meanwhile is not marked."""
    if not record:
        return
    at = record.get("requested_at")
    proof = at is not None and bool(ready or _offered(record))
    marks = {POLLED: True} if proof else {}
    drop = [HELPER_LAST, HELPER_STALE] if proof else [HELPER_LAST]
    conn.execute(
        "UPDATE runners SET control ="
        " NULLIF((control || %s) - %s::text[], '{}'::jsonb)"
        " WHERE workspace_id = %s AND id = %s"
        " AND control->>'requested_at' IS NOT DISTINCT FROM %s::text",
        (Jsonb(marks), drop, workspace_id, runner_id, at),
    )


def _offered(record: dict[str, Any]) -> bool:
    """Was `record` offered to a worker known to hold no predecessor's offer?"""
    return bool(record.get(OFFERED) and not record.get(WORKER_STALE))


def _owed(record: dict[str, Any] | None) -> bool:
    """May the helper still report on `record` (or on what it replaced)?"""
    if not record:
        return False
    handed = record.get(OFFERED) or record.get(POLLED)
    return bool(record.get(HELPER_STALE) or (handed and not record.get(HELPER_DONE)))


def _waited(record: dict[str, Any] | None) -> bool:
    """May the worker still wait on `record` (or on what it replaced)?"""
    if not record:
        return False
    held = record.get(OFFERED) and not record.get(WORKER_DONE)
    return bool(record.get(WORKER_STALE) or held)


def view(record: dict[str, Any] | None) -> dict[str, Any] | None:
    """The console's record: a dismissed one's fence is no request."""
    return record if record and record.get("state") else None


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat()


def _locked(conn: Any, workspace_id: str, runner_id: str) -> dict[str, Any] | None:
    if not valid_uuid(runner_id):
        raise NotFound("runner does not exist")
    row = conn.execute(
        "SELECT control FROM runners WHERE workspace_id = %s AND id = %s FOR UPDATE",
        (workspace_id, runner_id),
    ).fetchone()
    if row is None:
        raise NotFound("runner does not exist")
    return dict(row["control"]) if row["control"] else None


def _mark(
    conn: Any, workspace_id: str, runner_id: str, record: dict[str, Any]
) -> dict[str, Any]:
    """Store a fence mark: no state change, so no audit row."""
    conn.execute(
        "UPDATE runners SET control = %s WHERE workspace_id = %s AND id = %s",
        (Jsonb(record) if record else None, workspace_id, runner_id),
    )
    return record


def _write(
    conn: Any, workspace_id: str, runner_id: str, record: dict[str, Any]
) -> dict[str, Any]:
    conn.execute(
        "UPDATE runners SET control = %s WHERE workspace_id = %s AND id = %s",
        (Jsonb(record), workspace_id, runner_id),
    )
    detail = {"runner_id": runner_id} | {
        k: record.get(k) for k in ("action", "mode", "state", "target")
    }
    if record.get("reason"):
        detail["reason"] = record["reason"]
    _audit(conn, workspace_id, detail)
    return record


def _audit(conn: Any, workspace_id: str, detail: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO audit_log (workspace_id, action, detail) VALUES (%s, %s, %s)",
        (workspace_id, "runner_control", Jsonb(detail)),
    )


def request(
    conn: Any,
    workspace_id: str,
    runner_id: str,
    *,
    action: str,
    mode: str,
    target: str | None,
    from_version: str | None,
) -> dict[str, Any]:
    if action not in ACTIONS or mode not in MODES:
        raise Rejected("unknown control action or mode")
    if action == "upgrade" and parse_version(target) is None:
        raise Rejected("an upgrade needs a numeric target version")
    current = _locked(conn, workspace_id, runner_id)
    if current and current.get("state") in NON_TERMINAL:
        raise Rejected("a control request is already in progress on this runner")
    now = _now()
    record = {
        "action": action,
        "mode": mode,
        "state": "requested",
        "target": target,
        "from_version": from_version,
        "to_version": None,
        "reason": None,
        "requested_at": now,
        "updated_at": now,
    }
    if _owed(current):  # the helper may still report on the one replaced
        record[HELPER_STALE] = True
    if _waited(current):  # and the worker still wait on it
        record[WORKER_STALE] = True
    if current and current.get(HELPER_LAST):  # and may repeat its last word
        record[HELPER_LAST] = current[HELPER_LAST]
    return _write(conn, workspace_id, runner_id, record)


def report(
    conn: Any,
    workspace_id: str,
    runner_id: str,
    state: str,
    *,
    from_version: str | None = None,
    to_version: str | None = None,
    reason: str | None = None,
    requested_at: str | None = None,
) -> dict[str, Any] | None:
    """Apply a runner or helper report; the record after it, or None without
    one or when the report is not about it (FR-018): one naming another
    request; an unnamed one (protocol 20) before the record was handed to its
    sender, or one while its sender's fence holds, is a replaced request's. A
    report the transition table does not allow changes nothing."""
    record = _locked(conn, workspace_id, runner_id)
    if record is None:
        return None
    helper = state != "waiting"
    digest = hashlib.sha256(
        json.dumps([state, from_version, to_version, reason]).encode()
    ).hexdigest()
    if requested_at is None and helper:
        last = record.get(HELPER_LAST)
        if last and last.get("of") != record.get("requested_at"):
            if state in OUTCOMES and last.get("digest") == digest:
                return None  # a retry of the predecessor's last word
            # Anything else: the helper has moved on from the predecessor.
            record = {k: v for k, v in record.items() if k != HELPER_LAST}
            _mark(conn, workspace_id, runner_id, record)
    if requested_at is None and not helper and record.get(WORKER_STALE):
        # The predecessor's: it ends the worker's wait, and only a claim after
        # it hands this record out to the worker (FR-018).
        rest = {k: v for k, v in record.items() if k not in (WORKER_STALE, OFFERED)}
        _mark(conn, workspace_id, runner_id, rest)
        return None
    if requested_at is None:
        if helper and record.get(HELPER_STALE):
            if state in OUTCOMES:  # the predecessor's last word: the fence lifts
                rest = {k: v for k, v in record.items() if k != HELPER_STALE}
                rest[HELPER_LAST] = {"of": None, "digest": digest}
                _mark(conn, workspace_id, runner_id, rest)
            return None
        if not (_offered(record) or (helper and record.get(POLLED))):
            return None
    elif requested_at != record.get("requested_at"):
        return None
    now = record.get("state")
    if state == "waiting":
        allowed, after = now == "requested", "waiting"
    elif state == "started":
        allowed, after = now in ("requested", "waiting"), "running"
    elif state in OUTCOMES:
        allowed, after = now != "cancelled", state
    else:
        raise Rejected("unknown control report")
    # The helper acts only on a `running` answer; an outcome is its last word.
    marks: dict[str, Any] = {}
    if helper and (state in OUTCOMES or (after if allowed else now) != "running"):
        marks[HELPER_DONE] = True
    if helper and state in OUTCOMES and requested_at is None:
        marks[HELPER_LAST] = {"of": record.get("requested_at"), "digest": digest}
    if not helper and now not in NON_TERMINAL:  # the answer ends the wait
        marks[WORKER_DONE] = True
    if not allowed:
        return _marked(conn, workspace_id, runner_id, record, marks)
    changes: dict[str, Any] = {"state": after}
    # Runner-supplied text is redacted before it is stored (atc.redact).
    if from_version is not None:
        changes["from_version"] = redact_text(from_version, max_len=40)
    if to_version is not None:
        changes["to_version"] = redact_text(to_version, max_len=40)
    if reason is not None:
        # Redacted whole, then cut: a cut first could split a token past
        # what its pattern recognises.
        changes["reason"] = redact_text(reason, max_len=REPORT_MAX)[:REASON_MAX]
    if all(record.get(k) == v for k, v in changes.items()):
        return _marked(conn, workspace_id, runner_id, record, marks)
    return _write(
        conn,
        workspace_id,
        runner_id,
        record | changes | marks | {"updated_at": _now()},
    )


def _marked(
    conn: Any,
    workspace_id: str,
    runner_id: str,
    record: dict[str, Any],
    marks: dict[str, Any],
) -> dict[str, Any]:
    if all(record.get(k) == v for k, v in marks.items()):
        return record
    return _mark(conn, workspace_id, runner_id, record | marks)


def complete_on_register(
    conn: Any, workspace_id: str, runner_id: str, build_tag: str | None
) -> bool:
    """A registration at or above an upgrade's target, or after a running
    restart, is the request's success (FR-006), and the old worker's wait is
    over. Any other registration proves nothing of that: a waiting worker
    re-registers too."""
    record = _locked(conn, workspace_id, runner_id)
    if not record or record.get("state") not in NON_TERMINAL:
        return False
    changes: dict[str, Any] = {
        "state": "succeeded",
        "updated_at": _now(),
        WORKER_DONE: True,
    }
    if record.get("action") == "upgrade":
        if _below_target(build_tag, record) is not False:
            return False
        changes |= {
            "to_version": version_of(build_tag),
            "reason": f"registered {version_of(build_tag)}",
        }
    elif record.get("state") == "running":
        changes["reason"] = "registered after restart"
    else:
        return False
    _write(conn, workspace_id, runner_id, record | changes)
    return True


def actionable(
    conn: Any, workspace_id: str, runner_id: str, record: dict[str, Any] | None
) -> bool:
    """FR-007: may the helper act now? A safe request the runner never
    acknowledged is actionable only when the runner holds no lease and was last
    seen more than 5 minutes ago (it is gone, so nothing would be interrupted);
    a NULL `last_seen_at` proves no such absence."""
    if not record:
        return False
    mode, state = record.get("mode"), record.get("state")
    if state == "waiting" or (mode == "force" and state == "requested"):
        return True
    if mode != "safe" or state != "requested":
        return False
    row = conn.execute(
        """
        SELECT NOT EXISTS (
                   SELECT 1 FROM leases l
                   WHERE l.workspace_id = r.workspace_id AND l.runner_id = %s
               )
               AND r.last_seen_at < CURRENT_TIMESTAMP - INTERVAL '5 minutes'
               AS unattended
        FROM runners r WHERE r.workspace_id = %s AND r.id = %s
        """,
        (runner_id, workspace_id, runner_id),
    ).fetchone()
    return bool(row and row["unattended"])


def validate_request(
    runner: Any, *, action: str, mode: str, latest: str | None, status: str
) -> str | None:
    """The target of an eligible request (None for a restart), or `Rejected`
    naming the first condition that refuses it (FR-016). A runner below
    protocol 20 never reported `execution` or `helper` (stored NULL/false),
    so those facts are unknown there and its protocol is what it is told."""
    if action not in ACTIONS:
        raise Rejected(f"unknown action {action}")
    if mode not in MODES:
        raise Rejected(f"unknown mode {mode}")
    if status in ("pending", "revoked"):
        raise Rejected(
            f"the runner is {status}; it must have registered and not be revoked"
        )
    if runner.drain_requested:
        raise Rejected("the runner is draining; resume claiming first")
    speaks = runner.protocol or 0
    if speaks >= RUNNER_CONTROL and runner.execution != "container":
        raise Rejected(f"this runner runs on the host; {UPGRADE_HINT}")
    if speaks >= RUNNER_CONTROL and not runner.helper:
        raise Rejected(
            "this runner has no host helper; re-run `autop runner setup` on the"
            " machine to install it, or update there with"
            " `autop runner setup --upgrade`"
        )
    if speaks < RUNNER_CONTROL:
        raise Rejected(
            f"this runner speaks protocol {runner.protocol}; update it on the"
            " machine once with `autop runner setup --upgrade`"
        )
    record = runner.control or {}
    if record.get("state") in NON_TERMINAL:
        raise Rejected(
            f"a request is already in progress ({record.get('action')},"
            f" {record.get('state')})"
        )
    if action == "restart":
        return None
    want = parse_version(latest)
    if want is None:
        raise Rejected("no published runner version is known yet")
    have = parse_version(runner.build_tag)
    if have is None:
        # The claim never offers an upgrade to an unparsable version, so a
        # safe request would wait forever on a runner that keeps claiming.
        raise Rejected(f"this runner's version is unknown; {UPGRADE_HINT}")
    if have >= want:
        raise Rejected(
            f"this runner is already at {version_of(runner.build_tag)}"
            f" (latest {latest})"
        )
    return latest


def cancel_or_clear(
    conn: Any, workspace_id: str, runner_id: str
) -> dict[str, Any] | None:
    """`DELETE /control` (FR-018): a `requested` or `waiting` record becomes
    `cancelled` and is kept; a terminal one is cleared (None), down to the
    helper's fence while it may still report on it or repeat its last word; a
    `running` one is refused. No record, or only a fence, is a no-op."""
    record = _locked(conn, workspace_id, runner_id)
    if record is None or record.get("state") is None:
        return None
    state = record["state"]
    if state == "running":
        raise Rejected(RUNNING_REFUSED)
    if state in NON_TERMINAL:
        changes = {"state": "cancelled", "updated_at": _now()}
        return _write(conn, workspace_id, runner_id, record | changes)
    fence = {HELPER_STALE: True} if _owed(record) else {}
    if _waited(record):
        fence[WORKER_STALE] = True
    if record.get(HELPER_LAST):
        fence[HELPER_LAST] = record[HELPER_LAST]
    conn.execute(
        "UPDATE runners SET control = %s WHERE workspace_id = %s AND id = %s",
        (Jsonb(fence) if fence else None, workspace_id, runner_id),
    )
    detail = {k: record.get(k) for k in ("action", "mode", "target")}
    _audit(conn, workspace_id, {"runner_id": runner_id, **detail, "state": "cleared"})
    return None


# Each rule: the record's match and the plane-written time it ages by. A safe
# request ages by the runner's last contact (S4.6): a busy runner heartbeats.
_RULES = {
    "safe_requested": (
        "r.control->>'state' = 'requested' AND r.control->>'mode' = 'safe'",
        "r.last_seen_at",
    ),
    "force_requested": (
        "r.control->>'state' = 'requested' AND r.control->>'mode' = 'force'",
        "(r.control->>'requested_at')::timestamptz",
    ),
    "waiting": (
        "r.control->>'state' = 'waiting'",
        "(r.control->>'updated_at')::timestamptz",
    ),
    "running_upgrade": (
        "r.control->>'state' = 'running' AND r.control->>'action' = 'upgrade'",
        "(r.control->>'updated_at')::timestamptz",
    ),
    "running_restart": (
        "r.control->>'state' = 'running' AND r.control->>'action' = 'restart'",
        "(r.control->>'updated_at')::timestamptz",
    ),
}


def expire_all(db: Any, now: dt.datetime) -> int:
    """The timer (FR-019): fail every stuck record with its rule's reason, over
    every workspace; the runner is offered jobs again on its next claim."""
    failed = 0
    with db.transaction() as conn:
        for rule, (match, aged) in _RULES.items():
            cutoff = now - dt.timedelta(seconds=TIMEOUTS[rule])
            changes = {
                "state": "failed",
                "reason": REASONS[rule],
                "updated_at": now.isoformat(),
            }
            rows = conn.execute(
                "UPDATE runners r SET control = r.control || %s "
                f"WHERE {match} AND {aged} < %s "
                "RETURNING r.workspace_id, r.id, r.control",
                (Jsonb(changes), cutoff),
            ).fetchall()
            for row in rows:
                record = row["control"]
                detail = {"runner_id": str(row["id"])} | {
                    k: record.get(k)
                    for k in ("action", "mode", "state", "target", "reason")
                }
                _audit(conn, str(row["workspace_id"]), detail)
            failed += len(rows)
    return failed
