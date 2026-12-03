"""Accept structured defects reported by an epic-finalize run (spec 060 US1)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

from atc import projectconfig
from atc.flows import human_followup_results
from atc.projectconfig import policy
from atc.redact import redact_text
from atc.store import actions as outbox
from atc.store import counters

ACTION = "file_epic_finding"
MAX_FINDINGS = 10
MAX_FINDING_ROUNDS = policy.LIMIT_DEFAULTS["epic_finding_rounds"]
LIMITS = {"title": 120, "problem": 2_000, "evidence": 2_000, "repairs": 200}
FIELDS = frozenset({"repo", "key", *LIMITS, "fingerprint"})
CONTENT_FIELDS = frozenset({"repo", "key", *LIMITS})
KEY_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
MAX_JSON_BYTES = 32 * 1024


class Invalid(Exception):
    """The findings report is rejected as a whole."""


def fingerprint(epic_ref: str, repo: str, key: str) -> str:
    text = f"{epic_ref.strip().lower()}\n{repo.strip().lower()}\n{key.strip()}"
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def epic_ref(job: Any) -> str:
    return f"{job.packet.get('epic_repo') or job.repo}#{job.number}"


def rounds_key(ref: str) -> str:
    return f"epicfindings-rounds:{ref.lower()}"


def record_key(ref: str) -> str:
    return f"epicfindings:{ref.lower()}"


def allowed(conn: Any, job: Any) -> dict[str, tuple[int, str]]:
    """Release-set names resolved through this workspace's project repos."""
    covered = human_followup_results.covered(conn, job.workspace_id, job.project_id)
    names = {job.repo.lower()}
    names.update(str(name).lower() for name in job.packet.get("release_repos") or ())
    return {name: covered[name] for name in names if name in covered}


def validate(
    detail: Any, ref: str, repos: Mapping[str, tuple[int, str]]
) -> list[dict[str, Any]]:
    """Return canonical, redacted, duplicate-collapsed findings (V1-V11)."""
    if not isinstance(detail, Mapping) or set(detail) != {"version", "findings"}:
        raise Invalid("not a findings document")
    if type(detail.get("version")) is not int or detail["version"] != 1:
        raise Invalid("unsupported version")
    value = detail.get("findings")
    if (
        not isinstance(value, list)
        or not 1 <= len(value) <= MAX_FINDINGS
        or any(not isinstance(item, Mapping) for item in value)
    ):
        raise Invalid("findings must be a list of 1 to 10")

    found: dict[str, dict[str, Any]] = {}
    serializable: list[dict[str, str]] = []
    for number, item in enumerate(value, 1):
        if set(item) != FIELDS:
            raise Invalid(f"finding {number} does not have exactly {sorted(FIELDS)}")
        if any(
            not isinstance(item[name], str) or "\x00" in item[name] for name in FIELDS
        ):
            raise Invalid(f"finding {number} has an empty or non-text field")
        if any(not item[name].strip() for name in CONTENT_FIELDS - {"repairs"}):
            raise Invalid(f"finding {number} has an empty or non-text field")

        clean = {name: redact_text(item[name]) for name in FIELDS}
        target = repos.get(clean["repo"].strip().lower())
        if target is None:
            raise Invalid(
                f"finding {number} targets a repository outside the release set"
            )
        clean["repo"] = target[1]
        if len(clean["key"]) > 64 or KEY_RE.fullmatch(clean["key"]) is None:
            raise Invalid(f"finding {number} has an invalid key")
        if any(len(clean[name]) > limit for name, limit in LIMITS.items()):
            raise Invalid(f"finding {number} exceeds a field cap")
        expected = fingerprint(ref, clean["repo"], clean["key"])
        if clean["fingerprint"] != expected:
            raise Invalid(f"finding {number} has a foreign fingerprint")
        serializable.append({name: clean[name] for name in FIELDS})
        previous = found.get(expected)
        if previous is not None:
            if any(previous[name] != clean[name] for name in CONTENT_FIELDS):
                raise Invalid(
                    f"finding {number} repeats a fingerprint with different content"
                )
            continue
        clean["repo_id"] = target[0]
        found[expected] = clean

    accepted = list(found.values())
    try:
        size = len(
            json.dumps(serializable, ensure_ascii=False, separators=(",", ":")).encode()
        )
    except (TypeError, ValueError, UnicodeEncodeError):
        size = MAX_JSON_BYTES + 1
    if size > MAX_JSON_BYTES:
        raise Invalid("the findings exceed 32768 bytes")
    return accepted


def _lock_record(conn: Any, workspace_id: str, project_id: str, ref: str) -> None:
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"{workspace_id}:{project_id}:{record_key(ref)}",),
    )


def unfiled(
    conn: Any, workspace_id: str, project_id: str, ref: str, repo: str
) -> int | None:
    """Count unfiled findings for one repository, failing closed on bad data."""
    record = counters.evidence(conn, workspace_id, project_id, record_key(ref))
    entries = record.get("findings")
    if entries is None and not record:
        return 0
    if not isinstance(entries, Mapping):
        return None
    count = 0
    for finding in entries.values():
        if not isinstance(finding, Mapping):
            return None
        target = str(finding.get("repo") or "")
        issue = finding.get("issue")
        if not target or (issue is not None and type(issue) is not int):
            return None
        if target.casefold() == repo.casefold() and issue is None:
            count += 1
    return count


def clear_unfiled(conn: Any, workspace_id: str, project_id: str, ref: str) -> None:
    """Drop only unfiled findings while preserving filed and unreadable entries."""
    _lock_record(conn, workspace_id, project_id, ref)
    record = counters.evidence(conn, workspace_id, project_id, record_key(ref))
    entries = record.get("findings")
    if not isinstance(entries, Mapping):
        return
    kept = {
        fp: finding
        for fp, finding in entries.items()
        if not isinstance(finding, Mapping) or finding.get("issue") is not None
    }
    counters.set_evidence(
        conn, workspace_id, project_id, record_key(ref), {"findings": kept}
    )


def _plan_filing(
    conn: Any, job: Any, ref: str, finding: dict[str, Any], round_number: int
) -> None:
    fp = finding["fingerprint"]
    dedup = f"epic-finding:{job.project_id}:{fp}"
    payload = {name: finding[name] for name in FIELDS} | {
        "epic": ref,
        "epic_repo_id": job.issue_repo_id,
        "epic_number": job.number,
        "integration_branch": str(job.packet.get("branch") or ""),
        "finalize_repo": job.repo,
        "round": round_number,
        "job": job.id,
    }
    outbox.plan(
        conn,
        job.workspace_id,
        job.project_id,
        dedup,
        [
            outbox.Planned(
                kind=ACTION,
                dedup=dedup,
                repo_id=finding["repo_id"],
                payload=payload,
            )
        ],
        job_id=job.id,
        rearm=("done", "failed", "skipped"),
    )


def settle(conn: Any, plan: Any, job: Any, detail: Mapping, charged: Any) -> tuple:
    """Validate, refund and plan every finding in the terminal transaction."""
    from atc.flows.outcomes import epic_key, record_last_failure

    ws, pid = job.workspace_id, job.project_id
    ref = epic_ref(job)
    try:
        findings = validate(
            {"version": 1, "findings": detail.get("findings")},
            ref,
            allowed(conn, job),
        )
    except Invalid as exc:
        reason = f"findings report rejected: {exc}"
        record_last_failure(conn, ws, pid, epic_key(job), reason)
        return "failed", reason[:120]

    counters.refund(conn, ws, pid, epic_key(job), charged)
    _lock_record(conn, ws, pid, ref)
    record = counters.evidence(conn, ws, pid, record_key(ref))
    entries = dict(record.get("findings") or {})
    if all(
        isinstance(entries.get(finding["fingerprint"]), Mapping)
        and entries[finding["fingerprint"]].get("issue") is None
        for finding in findings
    ):
        for finding in findings:
            previous_round = entries[finding["fingerprint"]].get("round")
            _plan_filing(
                conn,
                job,
                ref,
                finding,
                previous_round if type(previous_round) is int else 0,
            )
        return "succeeded", f"{len(findings)} finding(s) already reported — filing"

    round_number = counters.bump(conn, ws, pid, rounds_key(ref))
    cap = projectconfig.limits_of(job.config)["epic_finding_rounds"]
    if round_number > cap:
        plan.escalate(
            "issue",
            "epic-findings-round-cap",
            cap_reason(record, findings, round_number, cap),
        )
        return "needs_human", "max finding rounds — needs a human"

    for finding in findings:
        fp = finding["fingerprint"]
        entries[fp] = {
            "repo": finding["repo"],
            "title": finding["title"],
            "round": round_number,
            # A new report is open until the executor reconciles its filing;
            # a closed predecessor must not clear the release gate meanwhile.
            "issue": None,
        }
    counters.set_evidence(conn, ws, pid, record_key(ref), {"findings": entries})

    for finding in findings:
        _plan_filing(conn, job, ref, finding, round_number)
    plan.add(
        "comment",
        "findings",
        job.number,
        at_repo=job.issue_repo_id,
        body=comment_body(job.repo, findings, round_number, cap),
    )
    return "succeeded", f"blocked by {len(findings)} finding(s) — filing bugs"


def record_filed(
    conn: Any,
    workspace_id: str,
    project_id: str,
    ref: str,
    fp: str,
    issue: int,
) -> None:
    """Attach a filed issue without losing a concurrent findings merge."""
    _lock_record(conn, workspace_id, project_id, ref)
    record = counters.evidence(conn, workspace_id, project_id, record_key(ref))
    entries = dict(record.get("findings") or {})
    current = entries.get(fp)
    if not isinstance(current, Mapping):
        return
    entries[fp] = dict(current) | {"issue": int(issue)}
    counters.set_evidence(
        conn, workspace_id, project_id, record_key(ref), {"findings": entries}
    )


def _ordinal(number: int) -> str:
    suffix = (
        "th"
        if 11 <= number % 100 <= 13
        else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    )
    return f"{number}{suffix}"


def cap_reason(
    record: Mapping[str, Any],
    findings: list[dict[str, Any]],
    round_number: int,
    cap: int,
) -> str:
    lines = []
    entries = record.get("findings")
    if isinstance(entries, Mapping):
        for item in entries.values():
            if not isinstance(item, Mapping):
                continue
            repo, issue = str(item.get("repo") or ""), item.get("issue")
            if repo and type(issue) is int:
                lines.append(f"- `{repo}#{issue}` (filed)")
            elif repo:
                lines.append(f"- `{repo}` — {item.get('title') or ''!s} (not filed)")
    lines.extend(
        f"- `{finding['repo']}` — {finding['title']} (not filed; cap reached)"
        for finding in findings
    )
    return (
        "Epic-finalize findings cap: finalize stopped on new defects for the "
        f"{_ordinal(round_number)} time after {cap} accepted rounds. Automation "
        "has stopped. Filed and unfiled findings:\n\n"
        + "\n".join(lines)
        + "\n\nReview the epic's findings and the integration branch, then remove "
        "`needs-human` to start a fresh finalize sequence."
    )


def comment_body(
    finalize_repo: str, findings: list[dict[str, Any]], round_number: int, cap: int
) -> str:
    lines = "\n".join(
        f"- `{f['repo']}` — {f['title']}"
        + (f" ({f['repairs']})" if f["repairs"] else "")
        for f in findings
    )
    return (
        f"Finalize of `{finalize_repo}` stopped on {len(findings)} defect(s) and "
        "published no release PR "
        f"(findings round {round_number} of {cap}). Autop is filing "
        "each as a `bug` sub-issue that blocks this epic; finalize runs again "
        f"once they are filed and closed:\n\n{lines}"
    )
