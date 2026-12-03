"""The `review_arbitration` ruling: the plane half of control spec 045 US3.

The runner reports one ruling per disputed finding (US2). `post` revalidates
it against the job (repository, PR, head, the exact finding set) and posts it
once as Autop Reviewer through the lease-fenced verdict poster (F045-2),
keeping the rulings on the post row; `settle` records those in the head-keyed
evidence `arbitration.rulings_at` reads and plans the one follow-up (F045-9):
a forced `pr_review` of H carrying the ruling, an `address_review` of the
upheld findings, or a `pre_review` whose builder carries the ruling. A
failed arbitration and a second decline of a ruled finding hand the PR to a
person (F045-7, FR-016).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any

from atc.flows import arbitration, rubric
from atc.flows import review_context as rc
from atc.github import pulls
from atc.redact import redact_text
from atc.store import actions as outbox
from atc.store import counters

if TYPE_CHECKING:
    from atc.flows.outcomes import Job, Plan
    from atc.verdicts import Posted

FAILED_POLICY, DECLINED_AGAIN_POLICY = (
    "review-arbitration-failed",
    "review-arbitration-declined-again",
)
FAILED_NOTE = "arbitration failed — needs a human"
DECLINED_AGAIN_NOTE = "declined an upheld finding — needs a human"
MOVED_NOTE = "PR head moved past the disputed head; ruling moot"
REASON_MAX = 1_200
_RULINGS = rc.RULING_WORDS
_HANDOFF_FINDING_MAX = 300
_HANDOFF_REASON_MAX = 2_000


def validate(
    block: Any, packet: Mapping[str, Any], repo: str, number: int, sha: str
) -> tuple[list[dict[str, str]], str]:
    """(rulings in packet order, "") or ([], the problem): the ruling must be
    the one this job asked for, one per packet finding (FR-010)."""
    if not isinstance(block, Mapping):
        return [], "no ruling block"
    if str(block.get("repo") or "").lower() != repo.lower():
        return [], "repository does not match the job"
    pr = block.get("pr")
    if isinstance(pr, bool) or not isinstance(pr, int) or pr != number:
        return [], "pull request does not match the job"
    if str(block.get("head_sha") or "").lower() != sha.lower():
        return [], "head SHA does not match the job"
    findings = {
        str(f.get("id")): str(f.get("text") or "")
        for f in packet.get("findings") or ()
        if isinstance(f, Mapping)
    }
    raw = block.get("rulings")
    if not isinstance(raw, list) or not all(isinstance(r, Mapping) for r in raw):
        return [], "rulings is not a list of objects"
    ids = [str(r.get("id")) for r in raw]
    if len(ids) != len(set(ids)) or set(ids) != set(findings):
        return [], "ruling ids are not exactly the job's finding ids"
    by_id: dict[str, dict[str, str]] = {}
    for r in raw:
        ruling = r.get("ruling")
        if not isinstance(ruling, str) or ruling not in _RULINGS:
            return [], f"unknown ruling for {r.get('id')}"
        reason = r.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            return [], f"empty reason for {r.get('id')}"
        reason = redact_text(reason.strip(), max_len=2 * REASON_MAX)
        if len(reason) > REASON_MAX:
            return [], f"reason for {r.get('id')} exceeds {REASON_MAX} characters"
        rid = str(r.get("id"))
        by_id[rid] = {
            "id": rid,
            "ruling": str(ruling),
            "reason": reason,
            "finding": findings[rid],
        }
    return [by_id[i] for i in findings], ""


def _note(head: str, rulings: list[Mapping[str, Any]]) -> str:
    from atc.flows.review import OPERATOR_NOTE_MAX

    header = (
        f"ARBITRATION RULING (Autop review arbitration on head {head[:12]}; "
        "binding on the findings it names; review everything else on its merits):"
    )
    parts = [
        (
            f"- {r.get('id') or 'F?'} {_RULINGS.get(str(r.get('ruling')), '?')}: ",
            " ".join(str(r.get("reason") or "").split()),
            "\n  Finding: ",
            " ".join(str(r.get("finding") or "").split()),
        )
        for r in rulings
    ]
    # FR-013: every ruling reaches the reviewer, each with its finding's text:
    # a block's share is split between its reason and its finding, so a long
    # reason cannot crowd the finding out.
    shares = rc.fair_shares(
        [len("".join(p).encode("utf-8")) for p in parts],
        OPERATOR_NOTE_MAX - len(header.encode("utf-8")) - len(parts),
    )
    blocks = []
    for (lead, reason, mid, finding), share in zip(parts, shares, strict=True):
        room = share - len((lead + mid).encode("utf-8"))
        cut = rc.fair_shares(
            [len(reason.encode("utf-8")), len(finding.encode("utf-8"))], room
        )
        block = lead + _cut(reason, cut[0]) + mid + _cut(finding, cut[1])
        blocks.append(rubric.clip(block, share))
    return "\n".join([header, *blocks])


def _cut(text: str, limit: int) -> str:
    """`text` within `limit` UTF-8 bytes, an ellipsis marking a cut."""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    if limit < 3:
        return raw[: max(0, limit)].decode("utf-8", "ignore")
    return raw[: limit - 3].decode("utf-8", "ignore") + "…"


def ruling_note(packet: Mapping[str, Any], rulings: list[Mapping[str, Any]]) -> str:
    """The forced review's operator note (FR-013)."""
    return _note(str((packet.get("pr") or {}).get("head_sha") or ""), rulings)


def ruling_note_from_rulings(head: str, rulings: Mapping[str, Mapping]) -> str:
    """The same note from the evidence's rulings: the `address_review`
    builder has no packet of the arbitration."""
    return _note(head, sorted(rulings.values(), key=_by_id))


def _by_id(r: Mapping[str, Any]) -> tuple[int, str]:
    rid = str(r.get("id") or "")
    return (int(rid[1:]) if rid[1:].isdigit() else 1 << 30, rid)


def _fenced(text: str) -> str:
    longest = run = 0
    for ch in text:
        run = run + 1 if ch == "`" else 0
        longest = max(longest, run)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"


def _inert(text: str) -> str:
    """The arbiter's reason read PR content: nothing in it may render as a
    plane marker (`<!--`), a tag or a mention in a Reviewer-authored body."""
    return _defang(text.replace("<", "&lt;").replace(">", "&gt;"))


def _defang(text: str) -> str:
    """Text that renders literally (fenced) still must not carry a plane
    marker the comment scanners match, a mention, or a link or image."""
    return (
        text.replace("<!--", "<\u200b!--")
        .replace("@", "@\u200b")
        .replace("](", "]\u200b(")
    )


def comment_body(packet: Mapping[str, Any], rulings: list[Mapping[str, Any]]) -> str:
    """One PR conversation comment (FR-011); the poster appends the job
    marker. Finding texts are fenced so no tag, mention or link renders."""
    head = str((packet.get("pr") or {}).get("head_sha") or "")[:12]
    stage = "pre-review" if packet.get("stage") == "pre_review" else "review"
    parts = [
        rc.MARKER,
        f"Autop review arbitration on head `{head}`: the coder declined "
        f"{len(rulings)} BLOCKING finding(s) of the {stage} without a code "
        "change; a fresh session of the reviewer's model ruled on each.",
    ]
    for r in rulings:
        parts.append(f"**{r['id']} — {_RULINGS[r['ruling']]}**: {_inert(r['reason'])}")
        parts.append(_fenced(_defang(r["finding"])))
    if any(r["ruling"] == "UPHOLD" for r in rulings):
        parts.append(
            "The coder must address the upheld finding(s); a second decline "
            "hands this PR to a person."
        )
    else:
        parts.append("The Reviewer App re-reviews this head with the ruling.")
    return "\n\n".join(parts)


def _counts(rulings: list[Mapping[str, Any]]) -> tuple[int, int]:
    upheld = sum(1 for r in rulings if r["ruling"] == "UPHOLD")
    return len(rulings) - upheld, upheld


def post(
    poster: Any, detail: Mapping[str, Any], stage: Callable[[list], bool]
) -> Posted:
    """Under the live lease (`VerdictStore.begin`): validate, re-read the PR,
    post once as Autop Reviewer (FR-010, FR-011). `stage` keeps the rulings
    on the post row before the post, so a replay or a reconciled post
    enforces the ruling GitHub shows, not a later attempt's."""
    from atc.verdicts import Posted

    rulings, problem = validate(
        detail.get("arbitration"),
        poster.packet,
        poster.repo,
        poster.number,
        poster.sha,
    )
    if problem:
        return Posted("failed", f"ruling rejected: {problem}", fail_job=True)
    pull = pulls.pull(poster.gh, poster._atc(), poster.repo, poster.number)
    if pull.get("state") != "open":
        return Posted("withheld", f"PR #{poster.number} is not open — no ruling")
    if rc.commit_oid((pull.get("head") or {}).get("sha")).lower() != poster.sha:
        return Posted("withheld", MOVED_NOTE)
    held = sorted(pulls.labels_of(pull).intersection(rc.HOLD_LABELS))
    if held:
        return Posted("withheld", f"on hold ({', '.join(held)}) — ruling withheld")
    if not stage(rulings):
        return Posted("withheld", "the post row passed to another attempt")
    comment = pulls.post_comment(
        poster.gh,
        poster._reviewer(),
        poster.repo,
        poster.number,
        poster._mark(comment_body(poster.packet, rulings)),
    )
    return Posted(
        "posted", _ruled_note(rulings), github_ids=[comment.get("id")], rulings=rulings
    )


def _ruled_note(rulings: list[Mapping[str, Any]]) -> str:
    overruled, upheld = _counts(rulings)
    return f"ruled: {overruled} overruled, {upheld} upheld"


def posted_rulings(
    raw: Any, packet: Mapping[str, Any]
) -> tuple[list[dict[str, str]], str]:
    """The rulings the post row kept (validated before the post) re-checked
    against the job's findings: what the settle records and enforces."""
    ids = [
        str(f.get("id")) for f in packet.get("findings") or () if isinstance(f, Mapping)
    ]
    if not isinstance(raw, list) or not all(isinstance(r, Mapping) for r in raw):
        return [], "the posted ruling is not on its post row"
    out = [
        {k: str(r.get(k) or "") for k in ("id", "ruling", "reason", "finding")}
        for r in raw
    ]
    if [r["id"] for r in out] != ids or any(r["ruling"] not in _RULINGS for r in out):
        return [], "the posted ruling does not match the job"
    return out, ""


def _keep_evidence_reset(conn: Any, ws: str, pid: str, key: str, head: str) -> None:
    """F045-5: the posted ruling vouches once — the per-head attempt count
    restarts; the row's head marks (declined, readied) stay. Only H's
    sequence: under the row lock (a claim's charge waits, or is seen), a
    count a later head's claim started is not this ruling's to erase."""
    counters.lock(conn, ws, pid, key)
    kept = counters.evidence(conn, ws, pid, key)
    if str(kept.get("head") or "").lower() != head:
        return
    counters.reset(conn, ws, pid, key)
    if kept:
        counters.set_evidence(conn, ws, pid, key, kept)


def settle(
    conn: Any,
    plan: Plan,
    job: Job,
    outcome: str,
    detail: Mapping[str, Any],
    charged: int | None,
) -> tuple[str, str]:
    """FR-012/FR-013/FR-016: in the settle transaction — the evidence, the
    counter reset and the one follow-up commit together."""
    posted = detail.get("posted") if isinstance(detail.get("posted"), Mapping) else {}
    state = posted.get("state")
    note = str(posted.get("note") or "")
    packet = job.packet
    head = str((packet.get("pr") or {}).get("head_sha") or "").lower()
    rulings: list[dict[str, str]] = []
    if state == "posted":
        # FR-010: the ruling GitHub shows — kept on the post row before the
        # post — not this report's block, which a retried attempt may vary.
        rulings, problem = posted_rulings(posted.get("rulings"), packet)
        if problem:
            state, note = "failed", problem
    if state == "posted":
        if not _record(conn, job, head, rulings):
            # FR-012: the evidence moved on to a newer head; this ruling has
            # no consequence there (no follow-up, no counter reset).
            return "skipped", MOVED_NOTE
        _plan_followup(conn, plan, job, head, rulings)
        return "succeeded", _ruled_note(rulings)
    if state == "withheld":
        return "skipped", note
    if outcome != "succeeded" and detail.get("head_moved"):
        # The runner saw the head move: the new head's review starts afresh.
        return "skipped", MOVED_NOTE
    why = note or str(detail.get("note") or "") or "no ruling"
    why = rubric.clip(redact_text(" ".join(why.split()), max_len=600), 300)
    plan.escalate(
        "pr",
        FAILED_POLICY,
        f"Autop could not arbitrate the declined finding(s) on this head ({why}). "
        "Decide them yourself: rule with `@autop-reviewer …`, push a change, or "
        "remove the needs-human label.",
        designated_reviewer=True,
    )
    return "needs_human", FAILED_NOTE


def _record(conn: Any, job: Job, head: str, rulings: list[dict[str, str]]) -> bool:
    """False when the row moved on to a newer head (its gate re-armed it):
    the ruling is moot there."""
    ws, pid = job.workspace_id, job.project_id
    key = arbitration.state_key(job.repo, job.number)
    counters.lock(conn, ws, pid, key)
    ev = counters.evidence(conn, ws, pid, key)
    if ev.get("head") and ev.get("head") != head:
        return False
    old = dict(ev.get("rulings") or {})
    fps = arbitration.finding_fingerprints(job.packet)
    for r in rulings:
        # The declined text's key, not the bounded text's (FR-016).
        old[fps[r["id"]]] = {
            "id": r["id"],
            "ruling": r["ruling"],
            # Whole (bounded by the builder): the builders forward it.
            "finding": r["finding"],
            "reason": r["reason"],
            "job_id": job.id,
        }
    counters.set_evidence(conn, ws, pid, key, {"head": head, "rulings": old})
    return True


def _plan_followup(
    conn: Any, plan: Plan, job: Job, head: str, rulings: list[dict[str, str]]
) -> None:
    packet = job.packet
    base = {"repo_id": job.repo_id, "number": job.number}
    upheld = any(r["ruling"] == "UPHOLD" for r in rulings)
    if packet.get("stage") == "pre_review":
        from atc.flows import gates

        _keep_evidence_reset(
            conn,
            job.workspace_id,
            job.project_id,
            gates.pre_review_state_key(job.repo, job.number),
            head,
        )
        spec = {"kind": "pre_review", **base, "issue": packet.get("issue")}
    elif upheld and packet.get("review_id"):
        spec = {"kind": "address_review", **base, "review_id": packet["review_id"]}
    else:
        spec = {
            "kind": "pr_review",
            **base,
            "forced": True,
            "note": ruling_note(packet, rulings),
            # FR-013: H's ruling binds H only; a moved head is not built.
            "arbitration_head": head,
        }
    plan.items.append(
        outbox.Planned(
            kind="enqueue",
            dedup=f"job:{job.id}:settle:followup",
            repo_id=job.repo_id,
            number=job.number,
            payload=spec,
        )
    )


def declined_again(
    conn: Any,
    plan: Plan,
    job: Job,
    *,
    stage: str,
    head: str,
    findings_md: str,
    forwarded: Iterable[str] = (),
) -> bool:
    """FR-016: a decline of an upheld finding, or of findings all ruled at
    this head already, is a disagreement no second arbitration settles.
    `forwarded`: the evidence keys of the upheld findings the declined round
    was given (`pr_jobs._with_upheld`)."""
    head = head.lower()
    ws, pid = job.workspace_id, job.project_id
    ruled = arbitration.rulings_at(conn, ws, pid, job.repo, job.number, head)
    if not ruled:
        return False
    fps = list(
        dict.fromkeys(
            [*forwarded, *(f["fp"] for f in arbitration.findings_of(findings_md))]
        )
    )
    upheld = [fp for fp in fps if (ruled.get(fp) or {}).get("ruling") == "UPHOLD"]
    if not upheld and not (fps and all(fp in ruled for fp in fps)):
        return False
    named = upheld or fps
    lines = "\n".join(
        "- {}: {}".format(
            _RULINGS.get(str(ruled[fp].get("ruling")), "?"),
            rubric.clip(
                " ".join(str(ruled[fp].get("finding") or "").split()),
                _HANDOFF_FINDING_MAX,
            ),
        )
        for fp in named
    )
    plan.escalate(
        "pr",
        DECLINED_AGAIN_POLICY,
        rubric.clip(
            "The coder declined again finding(s) Autop's review arbitration "
            "already ruled on this head; a second arbitration would not settle "
            "it. Decide them yourself: rule with `@autop-reviewer …`, push a "
            "change, or remove the needs-human label.\n" + lines,
            _HANDOFF_REASON_MAX,
        ),
        designated_reviewer=True,
    )
    if stage == "pr_review":
        counters.set_evidence(
            conn, ws, pid, f"prreview-terminal:{job.repo}#{job.number}", {"head": head}
        )
    return True
