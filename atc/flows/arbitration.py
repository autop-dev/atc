"""The `review_arbitration` job: the plane half of control spec 045 US1.

A coder's decline of a BLOCKING finding (a pre-review repair's `DECLINE:` on
a draft, an `address_review` round's `NO_CHANGE:` reply on a ready PR) used
to end the loop with no decider. Both settles now plan one `enqueue`
(`plan_trigger`); `followups.build` creates the job through `build_job`,
which re-reads the PR and the decline, and `gate` bounds it per head. The
runner executes the job (US2); the ruling's post and follow-ups are US3.
Nothing here posts or mutates the PR.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from atc import projectconfig, protocol, routing
from atc.db import Rejected
from atc.flows import review_context as rc
from atc.flows import rubric
from atc.github import pulls
from atc.github.client import GitHubError
from atc.redact import redact_text
from atc.services import Services
from atc.store import actions as outbox
from atc.store import counters
from atc.store.records import JobRecord, Project

if TYPE_CHECKING:
    from atc.flows.gates import Stop
    from atc.flows.outcomes import Job, Plan

KIND = "review_arbitration"
# F045-4: a head is arbitrated at most twice; a third dispute on the same
# head is a disagreement no further model run settles.
MAX_ARBITRATIONS_PER_HEAD = 2
# F045-6: a dispute this wide is a disagreement about the story, not a finding.
MAX_ARBITRATION_FINDINGS = 10
FINDING_MAX_BYTES, DECLINE_MAX_BYTES = 2_000, 4_000
CAP_POLICY, TOO_MANY_POLICY = (
    "review-arbitration-cap",
    "review-arbitration-too-many-findings",
)
CAP_NOTE = "arbitration cap reached on this head — needs a human"
TOO_MANY_NOTE = "too many declined findings for arbitration — needs a human"
PENDING_NOTE = "arbitration already pending on this head"
PRE_REVIEW_PENDING_NOTE = "arbitration pending on this head"
TOO_MANY_REASON = (
    f"The coder declined more than {MAX_ARBITRATION_FINDINGS} BLOCKING findings "
    "at once; Autop does not arbitrate a dispute that wide. Decide the findings "
    "yourself (rule with `@autop-reviewer …` or push a change), then remove the "
    "needs-human label."
)
CAP_REASON = (
    "Autop arbitrated two disputes on this head already; the reviewer and the "
    "coder still disagree. Decide the open findings yourself (rule with "
    "`@autop-reviewer …`, push a change, or remove the needs-human label to let "
    "the next review run)."
)
_LIVE = ("queued", "leased", "reconciling")
_PATH_RE = re.compile(r"`?([^\s`:]+):\d+")
# A quoted path may hold spaces: `a b.py:7`, `a b.py`:7, "a b.py:7", "a b.py":7.
_QUOTED_PATH_RE = re.compile(r"([`\"])([^`\"\n]+?)(?::\d+\1|\1:\d+)")
# A severity tag opening a line the strict parser rejects: any list marker
# or none, any emphasis around the tag.
_TAG_RE = re.compile(
    r"^\s*(?:(?:[-*+]|\d+[.)])\s*)?[*_]{0,3}\[(?P<sev>BLOCKING|SHOULD|NIT)\]",
    re.IGNORECASE,
)


def state_key(repo: str, pr: int) -> str:
    return f"arbitration:{repo}#{pr}"


def _digest(text: str) -> str:
    norm = " ".join(rubric._normalize_finding(text).split()).casefold()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def bounded(text: str) -> str:
    """A finding as the arbiter reads it: redacted (reviewer text a runner
    reported, a withheld pre-review body), then bounded. Idempotent, so a
    packet finding's text is its own bounded form. FR-007: a clipped finding
    ends with its whole text's digest, so findings that differ only past the
    limit stay distinct."""
    red = redact_text(text, max_len=2 * FINDING_MAX_BYTES)
    if len(red.encode("utf-8")) <= FINDING_MAX_BYTES:
        return red
    tag = f"\n[finding {_digest(text)}]"
    return rubric.clip(red, FINDING_MAX_BYTES - len(tag.encode("utf-8"))) + tag


def fingerprint(text: str) -> str:
    """F045-3: a finding's identity across rounds is its normalized text —
    the reviewer re-words nothing between a decline and its arbitration.
    FR-004: the text is the bounded one the arbiter rules on. A packet
    carries each finding's (`fingerprints`): its bounded text need not
    re-fingerprint to it (a clip that ends inside a token-shaped run)."""
    return _digest(bounded(text))


def blocking_lines(md: str) -> list[str]:
    """Every BLOCKING line in reviewer order, parsed or not (constitution
    IV: a malformed tag is still a finding, never dropped or merged): a
    parsed line in its `- [BLOCKING] text` form, an unparsed one as written.
    A body with no severity-tagged line is one finding, so a free-form
    request is still ruled; a body tagged SHOULD or NIT only has none."""
    out, tagged = [], False
    for line in rubric._unfenced_lines(md):
        line_tagged, found = _blocking(line)
        tagged = tagged or line_tagged
        if found:
            out.append(found)
    if not tagged and (md or "").strip():
        return [md.strip()]
    return out


def _blocking(line: str) -> tuple[bool, str | None]:
    """One unfenced line: (severity-tagged, its BLOCKING finding or None)."""
    parsed = rubric.parse_findings(line)
    if parsed:
        found = parsed[0].severity == "BLOCKING"
        return True, f"- [BLOCKING] {parsed[0].text}" if found else None
    if m := _TAG_RE.match(line):
        return True, line.strip() if m.group("sev").upper() == "BLOCKING" else None
    return False, None


def unruled_text(md: str, ruled: Mapping[str, Any]) -> str:
    """`md` without the BLOCKING findings ruled at this head: every other
    line (a SHOULD or NIT finding the approval gate forwards, prose, a
    fenced block) stays as written (FR-013, SC-005)."""
    md = (md or "").strip()
    if not any(_blocking(line)[0] for line in rubric._unfenced_lines(md)):
        # An untagged body is one finding (`blocking_lines`).
        return "" if md and fingerprint(md) in ruled else md
    out: list[str] = []
    fence: tuple[str, int] | None = None
    for line in md.splitlines():
        # `rubric._unfenced_lines`, keeping the fenced lines.
        if m := rubric._FENCE_RE.match(line):
            marker = m.group("fence")
            if fence is None:
                fence = (marker[0], len(marker))
            elif (
                marker[0] == fence[0]
                and len(marker) >= fence[1]
                and not m.group("tail").strip()
            ):
                fence = None
        elif fence is None:
            found = _blocking(line)[1]
            if found and fingerprint(found) in ruled:
                continue
        out.append(line)
    return "\n".join(out).strip()


def blocking_text(md: str) -> str:
    """The dispute's BLOCKING lines as a trigger carries them;
    `findings_of(blocking_text(md)) == findings_of(md)`."""
    return "\n".join(blocking_lines(md))


def findings_of(md: str) -> list[dict[str, str]]:
    """The disputed findings in reviewer order, one per BLOCKING line."""
    out: list[dict[str, str]] = []
    for line in blocking_lines(md):
        fp = fingerprint(line)
        if all(f["fp"] != fp for f in out):  # a repeated finding is ruled once
            out.append({"id": f"F{len(out) + 1}", "text": bounded(line), "fp": fp})
    return out


def focus_paths(findings: list[dict[str, str]], manifest: list[str]) -> list[str]:
    """The changed files the findings name (`path:line`, a path with spaces
    quoted), the runner's diff focus when the whole diff is over its limit
    (US2)."""
    known, out = set(manifest), []
    for f in findings:
        quoted = [q for q in _QUOTED_PATH_RE.finditer(f["text"]) if q.group(2) in known]
        named = [(m.start(), m.group(2)) for m in quoted]
        named += [
            (m.start(), m.group(1))
            for m in _PATH_RE.finditer(f["text"])
            if not any(q.start() <= m.start() < q.end() for q in quoted)
        ]
        for _, path in sorted(named):
            if path in known and path not in out:
                out.append(path)
    return out


def rulings_at(conn: Any, ws: str, pid: str, repo: str, pr: int, head: str) -> dict:
    """F045-3: rulings bind to the head they were given on; a moved head
    re-opens every finding."""
    ev = counters.evidence(conn, ws, pid, state_key(repo, pr))
    return dict(ev.get("rulings") or {}) if ev.get("head") == head else {}


def live_for_head(
    conn: Any, ws: str, pid: str, repo_id: int | None, pr: int, head: str
) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM jobs WHERE workspace_id = %s AND project_id = %s "
            "AND repo_id = %s AND kind = %s AND state = ANY(%s) "
            "AND (packet #>> '{pr,number}') = %s "
            "AND lower(packet #>> '{pr,head_sha}') = %s LIMIT 1",
            (ws, pid, repo_id, KIND, list(_LIVE), str(pr), head.lower()),
        ).fetchone()
        is not None
    )


def too_many(md: str) -> bool:
    return len({f["fp"] for f in findings_of(md)}) > MAX_ARBITRATION_FINDINGS


def plan_trigger(
    plan: Plan,
    job: Job,
    *,
    stage: str,
    head: str,
    findings_md: str,
    issue: Any = None,
    review_id: Any = None,
    reply_id: str | None = None,
    reply_kind: str | None = None,
) -> None:
    """F045-1: the decline asks for a decider in the settle's own action
    group; the builder re-reads everything, so the payload is only a pointer
    plus the findings the declined round was given — whole: the builder
    bounds each finding, and its source (a review body, a runner report)
    bounds the payload."""
    plan.items.append(
        outbox.Planned(
            kind="enqueue",
            dedup=f"job:{job.id}:settle:arbitration",
            repo_id=job.repo_id,
            number=job.number,
            payload={
                "kind": KIND,
                "repo_id": job.repo_id,
                "number": job.number,
                "head_sha": head,
                "stage": stage,
                "findings": findings_md,
                "issue": issue,
                "review_id": review_id,
                "reply_id": reply_id,
                "reply_kind": reply_kind,
            },
        )
    )


def _decline(
    svc: Services, reads, number: int, stage: str, reply_id, reply_kind
) -> tuple[str | None, str]:
    """The coder's parsed rationale, trusted by authorship only."""
    coder = rc.login_key(reads.bots["coder"])
    if stage == "pre_review":
        comments = pulls.issue_comments(svc.github, reads.token, reads.repo, number)
        body = rc.latest_coder_status_table(comments, reads.bots["coder"])
        return rubric.pre_review_decline_reason(body), "pre_review_decline"
    rid = str(reply_id or "")
    if reply_kind == "review" and rid.isdigit():
        try:
            reply = pulls.review_comment(svc.github, reads.token, reads.repo, int(rid))
        except GitHubError as exc:
            if exc.status != 404:  # a deleted reply is no rationale; else retry
                raise
            return None, "no_change_reply"
        # The id is the runner's report: the reply must be on this PR.
        if not str(reply.get("pull_request_url") or "").endswith(f"/pulls/{number}"):
            return None, "no_change_reply"
    else:
        # A conversation reply is reported by its GraphQL node id (`gh pr
        # view` comments) or its REST id; this PR's own comments bind it.
        comments = pulls.issue_comments(svc.github, reads.token, reads.repo, number)
        reply = next(
            (
                c
                for c in comments
                if rid and rid in (str(c.get("id")), c.get("node_id"))
            ),
            None,
        )
        if reply is None:
            return None, "no_change_reply"
    if rc.login_key(str((reply.get("user") or {}).get("login") or "")) != coder:
        return None, "no_change_reply"
    return rubric.address_review_no_change_reason(str(reply.get("body") or "")), (
        "no_change_reply"
    )


def build_job(
    svc: Services,
    project: Project,
    repo_id: int,
    number: int,
    *,
    head_sha: str,
    stage: str,
    findings: str,
    issue: Any = None,
    review_id: Any = None,
    reply_id: Any = None,
    reply_kind: str | None = None,
    priority: str = "P1",
) -> JobRecord:
    from atc.flows import review

    reads = review.Reads(svc, project, repo_id)
    pull = reads.pull(number)
    head = pull.get("head") or {}
    sha = rc.commit_oid(head.get("sha")).lower()
    if sha != head_sha.lower():
        raise Rejected("PR head moved past the disputed head")
    held = sorted(pulls.labels_of(pull).intersection(rc.HOLD_LABELS))
    if held:
        raise Rejected(f"automation hold ({', '.join(held)})")
    if (
        str((head.get("repo") or {}).get("full_name") or "").lower()
        != reads.repo.lower()
    ):
        raise Rejected("the PR head lives in a fork the coder cannot push to")
    reason, source = _decline(svc, reads, number, stage, reply_id, reply_kind)
    if not reason:
        raise Rejected("no trusted decline rationale on the PR")
    with svc.database().transaction() as conn:
        ruled = rulings_at(
            conn, project.workspace_id, project.id, reads.repo, number, sha
        )
    parsed = findings_of(findings)
    if not parsed:
        raise Rejected("no BLOCKING finding in the dispute")
    disputed = [f for f in parsed if f["fp"] not in ruled]
    if not disputed:
        raise Rejected("every disputed finding already ruled at this head")
    config = projectconfig.for_project(project)
    route = routing.flow_route(config, stage)
    files = pulls.changed_files(svc.github, reads.token, reads.repo, number)
    packet = {
        "pr": {
            "number": number,
            "head_sha": sha,
            "branch": str(head.get("ref") or ""),
            "base": str((pull.get("base") or {}).get("ref") or ""),
        },
        "stage": stage,
        "issue": issue,
        "findings": [{"id": f["id"], "text": f["text"]} for f in disputed],
        # Plane-only (the runner reads `findings`): each finding's identity
        # from its declined text. A bounded text need not re-fingerprint to
        # it, and the ruling's evidence must match a re-declined line (FR-016).
        "fingerprints": {f["id"]: f["fp"] for f in disputed},
        "decline": {
            "reason": rubric.clip(
                redact_text(reason, max_len=2 * DECLINE_MAX_BYTES),
                DECLINE_MAX_BYTES,
            ),
            "author": reads.bots["coder"],
            "source": source,
        },
        "review_id": review_id,
        "anchors": [a for a in (reads.spec_block(pull),) if a],
        "files": files,
        "focus_files": focus_paths(disputed, files or []),
        "limits": dict(review.DEFAULT_LIMITS),
        "route": route,
        "prompt_append": config.prompt_append(stage),
        "min_protocol": protocol.REVIEW_ARBITRATION,
    }
    return JobRecord(
        id=str(uuid.uuid4()),
        idempotency_key=_key(repo_id, number, sha, [f["fp"] for f in disputed]),
        project_id=project.id,
        kind=KIND,
        target=f"{reads.repo}#{number}",
        priority=priority,
        state="queued",
        packet=packet,
        repo_id=repo_id,
        runtime=route["full"].get("provider"),
        # The arbiter reads; the ruling is posted by the plane (US3).
        mutating=False,
    )


def finding_fingerprints(packet: Mapping[str, Any]) -> dict[str, str]:
    """Each packet finding's evidence key by id: the builder's, from the
    declined text (FR-004); a packet without one, its text's."""
    kept = packet.get("fingerprints")
    kept = kept if isinstance(kept, Mapping) else {}
    return {
        str(f.get("id")): str(
            kept.get(f.get("id")) or fingerprint(str(f.get("text") or ""))
        )
        for f in packet.get("findings") or ()
        if isinstance(f, Mapping)
    }


def _key(repo_id: Any, number: int, sha: str, fps: list[str]) -> str:
    return f"{KIND}:{repo_id}#{number}@{sha}:{'+'.join(sorted(fps))}"


def revalidate(conn: Any, workspace_id: str, repo: str, job: JobRecord) -> JobRecord:
    """FR-004: the builder's ruled-finding filter re-read under the counter
    lock, in the creating transaction before its idempotency check and gate:
    a ruling recorded after the build narrows the packet and its key; none
    left refuses the job."""
    pid, pr = job.project_id, job.packet["pr"]
    number, head = int(pr["number"]), str(pr["head_sha"])
    # Held until commit, as the gate holds it: a ruling recorded on this PR
    # waits for this job, or this job sees it.
    counters.lock(conn, workspace_id, pid, state_key(repo, number))
    ruled = rulings_at(conn, workspace_id, pid, repo, number, head)
    findings = job.packet["findings"]
    fps = finding_fingerprints(job.packet)
    left = [f for f in findings if fps[f["id"]] not in ruled]
    if not left:
        raise Rejected("every disputed finding already ruled at this head")
    if len(left) == len(findings):
        return job
    packet = dict(job.packet) | {
        "findings": left,
        "fingerprints": {f["id"]: fps[f["id"]] for f in left},
        "focus_files": focus_paths(left, job.packet.get("files") or []),
    }
    key = _key(job.repo_id, number, head, [fps[f["id"]] for f in left])
    return dataclasses.replace(job, packet=packet, idempotency_key=key)


def gate(
    conn: Any, job: Job, plan: Plan, idempotency_key: str
) -> tuple[Stop | None, Plan]:
    """F045-4: in the creating transaction — a moved head re-arms the count
    and drops the old head's rulings; one live arbitration per head; the
    third on a head hands the dispute to a person."""
    from atc.flows.gates import Stop

    ws, pid, key = job.workspace_id, job.project_id, state_key(job.repo, job.number)
    head = str((job.packet.get("pr") or {}).get("head_sha") or "").lower()
    # Held until commit: a concurrent build of this PR waits, then sees the
    # evidence and the job this one writes.
    counters.lock(conn, ws, pid, key)
    if counters.evidence(conn, ws, pid, key).get("head") != head:
        counters.reset(conn, ws, pid, key)
        counters.set_evidence(conn, ws, pid, key, {"head": head, "rulings": {}})
    attempts = counters.get(conn, ws, pid, key)
    if live_for_head(conn, ws, pid, job.repo_id, job.number, head):
        return Stop("skipped", PENDING_NOTE), plan
    prior = conn.execute(
        "SELECT id, state, note FROM jobs WHERE workspace_id = %s "
        "AND idempotency_key = %s FOR UPDATE",
        (ws, idempotency_key),
    ).fetchone()
    if prior is not None and (prior["state"], prior["note"]) == (
        "skipped",
        PENDING_NOTE,
    ):
        # FR-005/FR-006: skipped while another arbitration was live, this
        # finding set never ran; free its key so this build is gated afresh.
        conn.execute(
            "UPDATE jobs SET idempotency_key = %s WHERE workspace_id = %s AND id = %s",
            (f"{idempotency_key}:terminal:{prior['id']}", ws, prior["id"]),
        )
    elif prior is not None:
        # F045-3: this finding set already had its job on this head (the
        # insert returns that row); nothing runs, so nothing is charged.
        return Stop("skipped", PENDING_NOTE), plan
    if attempts >= MAX_ARBITRATIONS_PER_HEAD:
        plan.escalate("pr", CAP_POLICY, CAP_REASON, designated_reviewer=True)
        return Stop("needs_human", CAP_NOTE), plan
    counters.bump(conn, ws, pid, key)
    return None, plan
