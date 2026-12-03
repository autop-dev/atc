"""Explain a `pr_review` that stopped before any verdict (core d209ab4, #413).

Ported from dispatcher.py @829afa7: `REVIEW_ABORT_TOKEN`,
`_REVIEW_ABORT_REASONS`, `_REVIEW_ABORT_MAX_PATHS`, `_review_abort_body` and
`_explain_review_abort`, with the call site at the end of `pr_review`'s
chunking. Spec 297's skill-template and migration parts are not ported (D38).

Why: a diff-coverage or all-files-excluded abort left only a failed commit
status, so the author saw a PR that simply never got reviewed. One marked
comment per (head, reason) now says what was hit and what to do. An
invocation-budget overrun is deliberately not an abort any more: since
307aa9d it is a partial, non-approving review with its own remediation.

The split (D36, D44): the runner reports a structured `abort` in its failed
terminal report; the plane revalidates it against the job it dispatched and
plans one `review_abort` action in the terminal (epoch-checked) transaction,
in its own group so a failed lookup or post never holds up the job's other
steps. The executor (`atc.actions`) renders the body with the Reviewer App's
handle and posts it as Autop ATC (D31) only when no earlier comment of that
bot carries the token. Nothing the runner wrote is shown except manifest
paths (validated, escaped); the failure text comes from a fixed set, the
numbers from the plane's own packet.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from atc.flows import review_context as rc
from atc.flows import rubric

# D19 naming of the core's `<!-- autopilot-review-aborted … -->`.
TOKEN = "<!-- autop-review-aborted reason={reason} sha={sha} -->"
DIFF_COVERAGE = "diff-coverage"
ALL_FILES_EXCLUDED = "all-files-excluded"
REASONS = (DIFF_COVERAGE, ALL_FILES_EXCLUDED)
MAX_PATHS = 20
ALL_EXCLUDED_NOTE = "every changed file excluded by review.skip_files — no verdict"
INVALID_CHUNK_LIMIT = "invalid review chunk limit"
# The runner's chunking failures (`review_diff.review_chunks`,
# `review_coverage`). Anything else is shown generically: runner text never
# reaches the PR.
COVERAGE_FAILURES = frozenset(
    {
        "diff paths do not match changed-file manifest",
        "could not split diff at file boundaries",
        INVALID_CHUNK_LIMIT,
        "review context exceeds the runtime-safe input limit",
    }
)
_SHA = re.compile(r"[0-9a-f]{40}")


def token(reason: str, sha: str) -> str:
    return TOKEN.format(reason=reason, sha=sha)


def display_path(path: str) -> str:
    """One escaped line per path (`review_context.review_path_display`: no
    marker, tag or mention can survive), so a crafted path can neither forge
    this comment's dedup token nor ping anyone."""
    return rc.review_path_display(path)


def plan(detail: Mapping[str, Any], packet: Mapping[str, Any]) -> dict[str, Any] | None:
    """The `review_abort` action payload for a failed report, or None.

    Only a deterministic chunking abort on the head this job was bound to is
    explained; fetch failures, a moved head and reviewer faults keep only the
    status, as in the core."""
    raw = detail.get("abort")
    if not isinstance(raw, Mapping) or detail.get("head_moved"):
        return None
    reason = raw.get("reason")
    sha = str((packet.get("pr") or {}).get("head_sha") or "").lower()
    if reason not in REASONS or not _SHA.fullmatch(sha):
        return None
    if reason == ALL_FILES_EXCLUDED:
        manifest = {str(p) for p in packet.get("files") or ()}
        incremental = packet.get("incremental")
        if isinstance(incremental, Mapping):
            manifest |= {str(p) for p in incremental.get("files") or ()}
        paths = [
            p
            for p in dict.fromkeys(raw.get("paths") or ())
            if isinstance(p, str) and p in manifest
        ]
        return {"reason": reason, "sha": sha, "note": ALL_EXCLUDED_NOTE, "paths": paths}
    failure = raw.get("failure")
    failure = failure if failure in COVERAGE_FAILURES else "unrecognised diff failure"
    limits = packet.get("limits") if isinstance(packet.get("limits"), Mapping) else {}
    chunk_bytes = limits.get("max_diff_bytes")
    return {
        "reason": reason,
        "sha": sha,
        "note": f"incomplete diff coverage — {failure}",
        "failure": failure,
        "chunk_bytes": int(chunk_bytes) if isinstance(chunk_bytes, int) else 0,
    }


def body(payload: Mapping[str, Any], *, project_name: str, reviewer_bot: str) -> str:
    """`_review_abort_body`: receiver-owned prose plus names, numbers, the
    project, the head SHA, the status note and escaped changed paths — never
    PR text, operator notes, secrets or the configured globs."""
    reason = str(payload.get("reason") or "")
    if reason not in REASONS:
        raise ValueError(f"unknown review abort reason: {reason}")
    sha = str(payload["sha"])
    note = str(payload["note"])
    handle = reviewer_bot.removesuffix("[bot]")
    headlines = {
        DIFF_COVERAGE: "incomplete diff coverage",
        ALL_FILES_EXCLUDED: "every changed file is excluded from review",
    }
    intro = (
        f"The Autop `pr_review` job for head `{sha[:12]}` stopped before asking "
        "the reviewer for a verdict, so **no review was posted** and the "
        f"`Autop / pr_review` commit status is `failure` (`{note}`). Until a "
        "review completes, Autop Reviewer cannot approve this PR and it cannot "
        "auto-merge."
    )
    displayed = hit_prefix = hit_suffix = None
    if reason == DIFF_COVERAGE:
        failure = str(payload.get("failure") or "")
        hit = (
            "**Diff coverage check.** Autop could not map the PR diff onto "
            f"GitHub's changed-file list (`{failure}`), so it cannot prove that "
            "every changed file would be reviewed and it refuses to review a "
            "partial diff. Files over the per-file limit of "
            f"**{int(payload.get('chunk_bytes') or 0)} bytes** are normally "
            "reported as unreviewed rather than aborting, so this abort is about "
            "the diff's shape, not its size."
        )
        if failure == INVALID_CHUNK_LIMIT:
            remedies = [
                "- The review's per-file chunk limit is not positive, a plane "
                "configuration fault: report it to your Autop operator."
            ]
        else:
            remedies = [
                "- Request a fresh review (below) in case GitHub served an "
                "incomplete diff; if the abort repeats on the same head, split the "
                "PR or have a human review it."
            ]
    else:
        paths = [str(p) for p in payload.get("paths") or ()]
        entries = [f"- {display_path(p)}" for p in paths[:MAX_PATHS]]
        if len(paths) > MAX_PATHS:
            entries.append(f"- … and {len(paths) - MAX_PATHS} more")
        displayed = rubric.clip("\n".join(entries), rc.PRIOR_CONTEXT_MAX_BYTES)
        hit_prefix = (
            "**Review exclusions.** Every changed file matches project "
            f"`{project_name}`'s `review.skip_files` globs, so there is nothing the "
            f"automated review may look at ({len(paths)} file(s)):\n"
        )
        hit_suffix = (
            "\n\nAutop posts no verdict here on purpose: a PR that touches only "
            "excluded paths must never be bot-approved and auto-merged unreviewed."
        )
        hit = hit_prefix + hit_suffix
        remedies = [
            "- Have a human review and approve this PR — that is the intended path "
            "for excluded-only changes.",
            "- If these files should be reviewed after all, an operator narrows "
            f"`review.skip_files` in project `{project_name}`'s configuration.",
        ]
    common = (
        f"- Then request a fresh review: comment `@{handle}` on this PR from an "
        "account with write access to the repository (this bypasses the automatic "
        "round cap and clears `needs-human`)."
    )

    def render(hit_text: str) -> str:
        return "\n".join(
            (
                rc.MARKER,
                token(reason, sha),
                f"## Automated review did not run: {headlines[reason]}",
                "",
                intro,
                "",
                "### What was hit",
                hit_text,
                "",
                "### What you can do",
                *remedies,
                common,
                "",
                "<sub>Posted once per head SHA and abort reason. Job note: "
                f"`pr_review aborted — {note}`.</sub>",
            )
        )

    text = render(hit)
    if displayed is not None:
        # Reserve every receiver-owned section before the variable path list:
        # never clip away the remedies or the once-per-head footer.
        budget = rc.GITHUB_PUBLISH_BODY_MAX_BYTES - len(text.encode("utf-8"))
        text = render(f"{hit_prefix}{rubric.clip(displayed, budget)}{hit_suffix}")
    return text
