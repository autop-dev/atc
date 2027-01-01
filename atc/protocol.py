"""Runner protocol version range (plan.md §Runner protocol v1; decision D9).

Negotiated on `register` and on every `claim`: the highest version both sides
support is used and recorded on the attempt, with both build tags. Disjoint
ranges get HTTP 426 carrying only the plane's range — no job data.

Rule (workspace AGENTS.md): a wire-message change bumps this range here and in
`runner/autop_runner/protocol.py` in the same change set.
"""

from __future__ import annotations

from atc import __version__

# 16 — spec 027: below GIT_IDENTITY a runner commits as its
# machine, so the floor rose with it and such a runner drains with 426.
PROTOCOL_MIN = 16
# 2 adds GET /api/runner/v1/enrollment: the installer reads the tenant's
# configured policy behind an enrollment token without consuming it (D70).
# 3 — prepare_repo jobs (addressed to one runner; packet.runner_id)
# 4 — `packet.recover` on implement: the no-agent exact-SHA credential
#     recovery of a kept checkout (core 5885ecf, D78); the `issue_mention`
#     job kind (core f10f526, D86)
# 5 — the `reap_worktrees` job kind: a runner removes its finished and
#     stalled worktrees of one repo (spec 306, D94 item 4)
# 6 — `implementation_blocked` terminal handoffs (control C9)
# 7 — isolated Codex `retro` analyst (control C11)
# 8 — `service_info` on `detail` events: the attempt's cumulative
#     service-information snapshot, stored on the attempt (spec 004 US4;
#     the spec's "6" was taken by C9, DECISIONS.md S005)
# 9 — implement runs configured pre-review before PR creation (control C12).
# 10 — implement self-reviews then creates a draft for separate pre-review (C15).
# 11 — `epic_finalize` names the epic's repository (`packet.epic_repo`,
#      `packet.closes`) for a release in another repository (spec 012).
# 12 — implement stages the declared inputs a pinned feature ships in
#      `spec.files` beside its four documents (control spec 005 US1; the spec
#      names 11, taken on main by spec 012 first, and before that 7, taken by
#      C11).
# 13 — `pre_review` and the PR repair jobs (`ci_fix`, `conflict_fix`,
#      `address_review`, `apply_suggestion`, `address_issue_comment`) carry
#      the closing issue's pinned `spec` (implement's shape, declared inputs
#      included) and stage it to `.autop/spec/`, replacing any stale copy
#      (control C39, atc#54).
# 14 — `approval_gate` on pr_review: the repository's lowest severity that
#      withholds approval (control spec 018; the spec names 13, taken on main
#      by C39 first, DECISIONS.md G005).
# 15 — ci_fix terminal reports may carry a `ci_failure` classification
#      (control spec 020)
# 16 — the claim reply carries `git_identity`, the author and committer of
#      every commit the job makes (control spec 027)
# 17 — the `epic_human_followups` job kind: a tool-free analyst reads an
#      epic's frozen post-release source bundle (control spec 023 US2/US3)
# 18 — register carries runtime_auth (spec 029)
# 19 — the `project_audit` job kind (control spec 035; the spec names 16,
#      taken on main by spec 027 first)
# 20 — runner control: register reports execution/helper, claim reply carries
#      control_requested, GET/POST /control (control spec 028; the spec first
#      named 17, taken by spec 023, then 19, taken by spec 035)
# 21 — runner load samples: POST /load (control spec 028 US8)
# 22 — the review_arbitration job kind: a fresh reviewer-route session rules on
#      a coder's decline of a BLOCKING finding (control spec 045; 20 and 21
#      are spec 028's)
# 23 — claim `kinds: ["authoring_turn"]`: a runner's one reserved interactive
#      slot past its concurrency cap, and the `authoring_turn` job kind
#      (control spec 042 US12; the spec names 19, taken on main by spec 035
#      first, then 20 to 22 by specs 028 and 045, DECISIONS.md R042-4)
# 24 — per-repository read-only tokens for project audit fetches.
# 25 — the `setup_turn` job kind and claim filter; its packet carries setup
#      facts and the hash-pinned control-repository scaffold (spec 044 US2).
# 26 — epic_finalize terminal reports may carry structured findings
#      (control spec 060).
# 27 — routes carry the claiming runner's offered runtimes; fallback-runtime
#      claims are admitted by the plane (control spec 065).
# 28 — epic_finalize packets carry the epic's title and a bounded excerpt
#      (epic_title, epic_excerpt; control spec 071).
# 29 — the non-mutating `comment_interpret` job kind (control spec 074 US4).
# 30 — pre_review packets carry skip_files; verdict reports may carry
#      unreviewed_oversized (control spec 077).
# 31 — implement packets of direct epic stories carry epic_direct and need it
#      (control spec 078).
# 32 — pr_review packets may carry the closing issue's pinned `spec`; a runner
#      at 32 stages it beside the PR checkout and names its paths (control C90).
#      Not gated: an older runner ignores the key and keeps the anchor excerpt.
# 33 — agent packets may carry read_repos and need it (control spec 079).
# 34 — run outcomes may carry guard refusals in autop_blockers (spec 086);
#      register may carry tools_ready / tool_checks / tool_versions (spec 087).
# 35 — a runner's implementation hold accepts an open blocker labelled
#      release-ready (control spec 098).
# 36 — authoring_turn results may carry items[].assignees (control spec 099);
#      not gated.
# 37 — pre_review routes carry provider-independent effort and no cheap tier
#      (control spec 101 US1).
# 38 — implement packets carry pre_review_follows when a configured pre-review
#      reviews the draft: the coder skips its own dedicated code review
#      (control C101). Not gated: an older runner keeps the full self-review.
# 39 — solo registration names the profile and solo claims carry repo.git_dir
#      and the configured commit identity (control spec 106 US1).
PROTOCOL_MAX = 39

# The lowest negotiated version at which a runner understands each
# wire-visible feature. A job that needs one says so in its packet
# (`packet.min_protocol`) and the claim query offers it only to a claim
# negotiated at that version or higher (`LeaseStore.claim_next`); planners
# also check a runner's registered version before addressing it. A new
# feature under an existing version is one more constant here.
PREPARE_REPO = 3
RECOVER = 4
# A protocol-3 runner has no `issue_mention` executor; it would abandon the
# job effect-free on every claim instead of leaving it for a newer runner.
ISSUE_MENTION = 4
# A protocol-4 runner has no `reap_worktrees` executor (it would abandon it).
REAP = 5
FALLBACK_CLAIM = 27
CODEX_RETRO = 7
# Below it a `service_info` member is dropped with reason `protocol`
# (`atc.store.service_info.strip`).
SERVICE_INFO = 8
LOCAL_PRE_REVIEW = 9
DRAFT_FIRST = 10
# A protocol-10 runner would write `Closes #N` against its own repository.
CROSS_REPO_EPIC = 11
# A runner below 12 stages only the four fixed spec documents; it would run
# the agent without the declared inputs.
SPEC_INPUTS = 12
# A runner below 13 stages `packet.spec` only for implement: a repair would run
# against a missing or stale spec left in a reused worktree (C39).
REPAIR_SPEC = 13
# A runner below 14 ignores the gate and would approve past a gated finding.
APPROVAL_GATE = 14
# Below it a runner never sends `ci_failure`: its ci_fix settles as before.
CI_CLASSIFICATION = 15
# A runner below it ignores `git_identity` and commits as its machine (spec
# 027); PROTOCOL_MIN rose to it, so such a runner drains with 426 instead.
GIT_IDENTITY = 16
# Below it a runner reports no login state; the console shows 'not reported'
# (spec 029).
RUNTIME_AUTH = 18
# A runner below 17 has no `epic_human_followups` executor (it would abandon it).
HUMAN_FOLLOWUPS = 17
# Below 24 the audit executor cannot request per-repository fetch tokens.
PROJECT_AUDIT = 24
# A runner below 20 is never handed a control request (spec 028).
RUNNER_CONTROL = 20
# A runner below 21 starts no load sampler (the runner's gate); its console
# `load.runner` stays null.
RUNNER_LOAD = 21
# A runner below it has no `review_arbitration` executor (it would abandon it).
REVIEW_ARBITRATION = 22
# A runner below 23 has no `authoring_turn` executor and no interactive slot.
AUTHORING = 23
# A runner below 25 has no `setup_turn` executor and must not receive one.
SETUP_TURN = 25
# Below it an epic_finalize runner never reports structured findings.
EPIC_FINDINGS = 26
EPIC_CONTEXT = 28
# Below it a runner has no isolated unified-comment interpreter.
COMMENT_INTERPRET = 29
# Optional pre_review coverage fields; older peers keep today's behaviour.
PRE_REVIEW_COVERAGE = 30
# Below it a runner does not understand universal pre-review effort or the
# built-in pre-review contract (control spec 101).
PRE_REVIEW_BUILTIN = 37
# A runner below 31 refuses an epic packet without an epic/ base.
EPIC_DIRECT = 31
# pr_review packets may carry the pinned `spec`; never a min_protocol (C90).
REVIEW_SPEC = 32
# A runner below 33 has no read-repository checkout or token support.
READ_REPOS = 33
# Below it a runner reports no mobile tool inventory (control spec 087).
RUNNER_TOOLS = 34
# Below it a runner never reports gate-time Autop guard refusals.
AUTOP_BLOCKERS = 34
# Below it a runner's implementation hold rejects a release-ready blocker.
READY_BLOCKER = 35
SOLO_RUNNER = 39
PLANE_TAG = f"atc/{__version__}"


def negotiate(runner_min: int, runner_max: int) -> int | None:
    """Highest common version, or None when the ranges are disjoint."""
    low, high = max(PROTOCOL_MIN, runner_min), min(PROTOCOL_MAX, runner_max)
    return high if low <= high else None
