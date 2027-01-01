# Decisions — atc

Dated decisions taken while implementing issues in this repository. Design
decisions for a pinned spec live with that spec in `autop-dev/control`.

## Issue #88 — keep local-forge migration history append-only

### 2026-12-28 — Number the events migration 0032

The pinned US7 tasks call the events migration `0031_forge_events.sql`, but the
assigned integration base already contains US6 as
`0031_forge_reviews.sql`. Add the events table as `0032_forge_events.sql`
instead of renaming or replacing the applied review migration. The schema and
all US7 behavior remain exactly as pinned; only the collision-free migration
number differs.

## Issue #25 — order revocation cleanup across workspace access kinds

### 2026-12-12 — Use one workspace order for membership and Viewer cleanup

For spec 097 FR-008, read both grant sets under the target tenant lock, then
visit their combined workspace ids in ascending order, retaining project-id
order within each workspace. Keep the existing member and Viewer revoke paths
and their transaction, detach and audit behavior. The tenant lock prevents
concurrent grants from changing the cleanup sets.

Rejected: separate sorted passes for memberships and Viewers, because two
accounts with opposite access kinds in the same two workspaces still acquire
workspace locks in opposite orders. Compatible tenant locks alone cannot
prevent that cycle. Two-connection regressions pause after the first cleanup,
observe the competing revocation blocked, then require both revocations to
commit with all grants removed and exactly one audit per transition. Both
starting accounts are covered, including reapproval without restored access.
PostgreSQL execution remains reserved for the declared CI gate.

Superseded the same day: the merged loop still crossed on projects within one
workspace, so revocation now pre-locks all its projects, then all its
workspaces (see "Lock tenants with NO KEY UPDATE, not UPDATE" below). The
two-connection regressions above are kept and pass under that order.

## Issue #25 — serialize member runner detach with revocation

### 2026-12-12 — Lock the detach audit actor before the project

For spec 097 FR-008, runner detach takes the audit actor's tenant key-share
lock before locking the project, matching attachment and the tenant-first
revocation order. Rejected: keeping project-first locking and relying on the
audit insert's implicit foreign-key lock, which can deadlock against a
revocation holding the member's tenant lock while waiting for that project.

Two-connection regressions cover detach-first and revoke-first execution,
observed lock blocking, exactly one detach audit, completed revocation,
preserved source runners, and no restored attachment on reapproval.
PostgreSQL execution remains reserved for the declared CI gate.

## Issue #25 — serialize sessions and Viewer grants with revocation

### 2026-12-12 — Lock tenants with NO KEY UPDATE, not UPDATE

Every tenant row lock that serializes with platform revocation (revocation,
level changes, project-member grants by id or login, Viewer changes, session
creation, approval) now takes `FOR NO KEY UPDATE`. Those operations still
exclude each other, because the mode conflicts with itself. It no longer
conflicts with the `FOR KEY SHARE` lock that PostgreSQL takes for every
foreign-key insert that references the tenant. Review rounds kept finding
one more path that held a project lock and then inserted a row naming the
member's tenant (runner attach, then runner detach's audit row), which
deadlocked against revocation's tenant-then-project order. With the weaker
mode a foreign-key reference can never wait on revocation, so the whole
class goes away, including two admins revoking each other at once. Revocation's own
`UPDATE tenants` changes no key column and takes the same mode, so it never
upgrades. Rejected: keeping `FOR UPDATE` and reordering each path to take
the tenant first, because every new audit or foreign-key insert under a
project lock would have reopened the deadlock.

Revocation's cleanup then locks every affected project and then every affected
workspace, each in id order, before revoking memberships and Viewer grants.
Locking them per cleanup loop let two revocations crossing workspaces
(A a member in X and Viewer in Y, B the reverse) take X and Y in opposite
orders. The global order is tenant, then projects, then workspaces. A grant
takes one project and then its workspace, and a Viewer change takes one
workspace, so neither can form a cycle with it. Rejected: one merged loop
sorted by workspace, because the membership statement locks a project before
its workspace and two revocations in one workspace could still cross on
projects.

### 2026-12-12 — Recheck access under the tenant lock

For spec 097 FR-008, session creation locks the tenant and checks its current
level in the insertion transaction. A refused creation returns the existing
OAuth waitlist response without a session cookie or sign-in audit. Viewer
changes acquire the target tenant lock before the workspace lock; grants
reject Pending targets, while revocation can still remove their existing
grants. Rejected: relying on the callback's tenant snapshot or an unlocked
Viewer eligibility check, because revocation can commit before either insert.

Regression coverage checks the post-upsert callback interleaving and both
transaction orderings for session creation and new/existing Viewer grants,
including reapproval. PostgreSQL execution is reserved for the declared CI
gate. The pinned plan's console quickstart requires an interactive browser
and a person; it is not attempted in this headless backend repair.
Visual verification: pending human.

## Issue #22 — exercise the production Git transport allowlist

### 2026-12-06 — Serve the seam origin over loopback HTTPS

Use Git smart HTTP behind a loopback-only TLS server for the seam's throwaway
bare origin. The test creates an ephemeral self-signed CA/server certificate,
passes only its public certificate through `GIT_SSL_CAINFO`, and verifies
`git ls-remote` with the runner's scrubbed production Git environment before
starting the flow. The private key remains in pytest's temporary directory and
neither it nor an authenticated URL is logged.

Keep the runner's `GIT_ALLOW_PROTOCOL=https:ssh` and
`protocol.file.allow=never` policy unchanged. Loopback SSH was rejected because
it would require an sshd and host-key lifecycle in every Nightly environment;
the HTTPS fixture needs only Git, Python, and OpenSSL already present there.

## Issue #20 — keep the seam on an allowed Git transport

### 2026-12-06 — Feature Design: serve the throwaway origin on loopback

Keep the runner's `protocol.file.allow=never` hardening unchanged and expose
only the seam test's temporary bare repository through a short-lived `git
daemon` bound to `127.0.0.1`. The daemon exports only the test's temporary bare
repository and enables receive-pack so the real runner can perform its
remote-head reads, fetches, and the scripted coder's constrained push over
`git://`; a pytest finalizer always stops it. The URL contains neither
credentials nor tokens.

Regression coverage uses that URL as the workspace clone's `origin`, while
retaining the bare repository for direct post-run assertions. Rejected: a
test-only runner escape hatch for file transport, because the seam can exercise
the production hardening unchanged over a transport it already permits.

## Issue #474 — declared CI gates wait for missing runs

### 2026-12-02 — Do not dispatch a workflow for an absent check

The stakeholder chose option 3 in the issue's marker-backed question. A
`workflow_dispatch` run does not populate a pull request head's
`statusCheckRollup`, so it cannot satisfy the declared gate. ATC therefore does
not add `ci_workflow`, infer a workflow, or dispatch one.

Persist the first ready observation per PR head and allow 15 minutes before the
existing one-time `declared-ci-gate-missing` hand-off. Do not hand off while any
workflow run for that head is queued or in progress. If the declared check later
succeeds on the same head, clear only ATC's own missing-gate escalation and
label, leave human and other-policy holds untouched, and explain the recovery in
one comment. The marked control-plane hand-off and recovery comments never
create coder work. Reopening an unchanged approved PR is outside this issue.

## Issue #467 — release only the current integration head

### 2026-11-30 — Feature Design: bind a merged release to its branch head

Treat a merged release PR as the repository's release only while the PR's
recorded head SHA equals the current integration-branch head. Read that branch
head before classifying the release; if it advanced, continue through the
existing open/ready states so the sweep dispatches another `epic_finalize` job
and keeps the epic open. The replacement finalize uses the unchanged release
pipeline, including the deploy-blockers gate and coordinated status table.

A deleted integration branch retains the existing merged result because there
is no longer a branch head with unreleased work. An incomplete successful
branch response defers the release rather than closing the epic. Rejected:
comparing only the merged commit to the default branch, which is sensitive to
the repository's merge method, and storing another release cursor, because
GitHub already preserves both SHAs needed for the freshness decision.

## Issue #464 — redact deployment identifiers

### 2026-11-30 — Feature Design: placeholders in docs, required transport inputs

Use documented placeholders for operator-owned deployment values while keeping
public product names and URLs. Require the VM project, zone, and name through
environment variables and fail before cloud access when one is missing. The
workflow stays byte-identical. Its deploy job recovers the instance name from
the numeric instance id in the OS Login certificate created by its preceding
upload, then verifies that id through the existing instances-list permission.
This compatibility path is limited to the GitHub Actions `deploy` job; direct
calls still require all three variables. Rejected: retaining a production
default in the script or changing unrelated workflow behavior.

## Issue #456 — migration 0001 remains compatible after reference cleanup

### 2026-11-29 — Feature Design: accept one digest-only historical checksum

Keep the cleaned migration 0001 as the sole SQL source for fresh databases,
and teach the shared revision check to accept its one pre-cleanup checksum as a
digest-only compatibility entry. Key the entry by both migration version and
the cleaned file's expected checksum, so it applies only to this exact
historical transition; an unknown recorded checksum, a future edit of migration
0001, or a mismatch in any other migration still fails closed. Because both the
migration runner and readiness use the shared check, an existing database keeps
its truthful recorded checksum and remains ready without rewriting migration
history.

Regression coverage applies the cleaned migration 0001, substitutes the
historical recorded digest to model an existing database, migrates the remaining
revisions, and verifies readiness. Existing fresh-database and unknown-checksum
tests continue to cover the other two paths. Rejected: updating the stored
checksum to claim that the cleaned bytes were applied, and restoring the removed
reference even in a fixture; both would misrepresent history or violate the
reference-cleanup requirement.

## Issue #428 — refused sweep picks stay unclaimed and visible

### 2026-11-27 — Feature Design: dispatch before claiming and escalate epic routing refusals

Build and persist a picked implement job before moving its board card to In
Progress. A builder refusal therefore leaves the card in Todo, changes the
pick's existing trace row from `picked` to `refused` with the exact exception
text, and does not acquire the whole-epic lock. A successfully created job is
still dispatched when the later board write fails, preserving the existing
fail-open claim semantics while ensuring there is always a console-visible job
behind an In Progress claim made by this path.

An `epic-base:` refusal is a human-correctable authoring problem, so plan the
normal `escalate` outbox action against the picked story with policy
`implement-epic-base-refused`. Its explanation includes the exact refusal and
a concrete fix; the cross-repository blocker case specifically directs the
author to remove the blocker and hold the sibling without `autop`, or to model
the epic as an integration epic with `Release order:`. The action identity is
stable for the story and refusal text, making repeated sweeps idempotent while
the action is pending or done; a deliberate removal of `needs-human` re-arms a
completed action if the same refusal remains.

Regression coverage proves a cross-repository sibling blocker leaves the
story in Todo, creates no job, records `decision=refused`, posts one actionable
escalation, and does not repeat it on the next sweep. Rejected: rolling the card
back after claiming, because that adds a second fallible board mutation and a
window where observers still see an unexplained claim; escalating on the epic,
because holding the refused story is the smallest scope and directly prevents
its next pick. The documented workspace-root architecture checkout was not
available in this checkout, so this design follows the repository
`AGENTS.md`, issue evidence, and the inspected sweep/outbox contracts.

## Issue #439 — offline runner masks a missing mobile capability

### 2026-11-28 — Feature Design: diagnose capabilities from online runners

Keep every registered, non-draining runner in the later claim-readiness checks,
but limit the queue's missing-capability diagnosis to online runners that cover
the job's repository. This makes the fixed queue text describe the best runner
that can claim now: an offline fully capable runner cannot hide `mobile-ios`
from an online Android-only runner, while a repository with no online runner
continues to use the existing `a capable runner to come online` state.

Regression coverage registers an online partial-capability runner alongside an
offline full-capability runner and requires the queue to name the online
runner's missing capability. Rejected: filtering offline runners from the
whole capability set, because they must remain visible to the later online and
runtime checks and become claimable after their next heartbeat. The documented
workspace-root architecture checkout was not available in this checkout, so
this design follows the repository `AGENTS.md`, issue evidence, and the
integration branch's existing queue contract.

## Issue #416 — protocol-32 runners can claim read-repository jobs

### 2026-11-24 — Feature Design: give read repositories their own protocol version

Protocol 32 is already the default-branch contract for pinned review specs
(`REVIEW_SPEC`), so preserve that allocation and move the integration branch's
read-repository wire contract to the next common unused version, 33. Raise the
plane ceiling and `READ_REPOS` together while keeping the floor at 16. Every
packet carrying `read_repos` consequently requires 33, and the read-token
boundary uses the same constant, so a runner advertising only 32 can neither
claim the packet nor mint a sibling-repository token. The runner integration
story must mirror 33 before advertising read-repository support.

Regression coverage proves a protocol-32 runner leaves a read-repository job
queued, a protocol-33 runner can claim it, and an attempt below `READ_REPOS`
is refused at the token boundary. Rejected: moving pinned review specs away
from their already released version, or changing only the plane ceiling while
leaving packet/token gates at 32; either choice would preserve an ambiguous
capability advertisement. The documented workspace-root architecture checkout
was not available in this checkout, so this design follows the repository
`AGENTS.md`, issue evidence, and the inspected default and integration heads.

## Issue #354 — unified comment interpretation jobs

### 2026-11-14 — Allocate protocol 29 after integration-branch collisions

The pinned contract names protocol 26 at its inspected heads and explicitly
requires the next common unused version if another feature has taken it. The
integration branch now uses 26 for structured epic findings, 27 for fallback
runtime claims, and 28 for bounded epic context, so ATC allocates 29 to
`comment_interpret` and keeps the compatible protocol floor at 16. The runner
story in the same epic must mirror 29 before advertising interpreter support.

## Issue #336 — external feedback bypasses the terminal PR-head hold

### 2026-11-10 — Feature Design: share the terminal hold across automated reviewers

The head-scoped `prreview-terminal:<repo>#<pr>` tuple records that automated
review work on a PR head has already exhausted its retry path and been handed
to a person. Apply that tuple to both Autop Reviewer feedback (`source="bot"`)
and configured external-reviewer feedback (`source="external"`) at the two
existing enforcement points: webhook intake and the shared job-creation gate.
On a matching or unreadable head, suppress intake or create the same skipped
terminal job and consume its formal review; on a demonstrably moved head,
clear the tuple and admit the feedback.

Keep the Reviewer-App retry-progress and backoff checks exclusive to
`source="bot"`. External feedback retains its own per-head round counter and
cap, which runs only after the terminal tuple permits admission. Human feedback
and mentions remain outside the terminal gate, and a person's activity still
re-arms the plane-owned tuple without removing the operator-owned
`needs-human` label. Cover both the webhook path and direct/shared creation
path so alternate producers cannot bypass the invariant. Rejected: relying
only on intake, which leaves console and follow-up creation paths exposed, or
classifying external feedback as Reviewer-App feedback, which would couple two
independent retry policies.

The documented workspace-root architecture checkout was not available at
in this checkout; this design therefore follows the repository `AGENTS.md`, the
issue contract, and the integration branch's existing terminal-hold semantics.

## Issue #319 — fallback repo-less scenario uses an invalid runner name

### 2026-11-10 — Feature Design: separate fixture IDs from runner names

Keep the parametrized state ID `repo_less`, which describes the scenario in
Python, but translate underscores to hyphens when deriving runner names. This
preserves the existing repo-capability setup and claim assertion while making
both runners satisfy the production `^[a-z0-9][a-z0-9-]{0,62}$` name contract.
The repaired parameter remains the regression coverage: its primary runner
reports only `acme/control`, and the configured fallback must still claim the
`acme/api` job.

Rejected: weakening the runner-name validator, because underscores are not in
the public name contract; and special-casing only `repo_less`, because deriving
a wire-valid fixture name from every descriptive state is simpler and prevents
the same harness defect when another underscore-separated state is added.

## Issue #318 — downgraded replay returns fallback-only work

### 2026-11-10 — Feature Design: replay against the response's runtime set

A live request-id replay keeps its original lease, but its response is rebuilt
from the runner capability re-read inside the replay transaction. Extend the
replay's minimum-protocol calculation with that same runtime set: when the job's
primary runtime is absent and a configured fallback runtime is present, require
`FALLBACK_CLAIM` in addition to the job's existing packet and kind minimums.
This makes the compatibility check describe the packet the replay will return,
including the transaction-time `runner_runtimes` stamp, while preserving replay
for a runner that can execute the primary at an older negotiated protocol.

The regression test takes fallback-only work at protocol 27, refuses the same
request id at protocol 26 without disturbing the live lease, and then proves a
compatible replay still returns the original attempt and epoch. Rejected:
persisting whether the original claim used a fallback, because replay already
uses current capabilities for its response and needs no new storage contract;
and rejecting every route with configured fallbacks below protocol 27, because
an older runner that offers the primary does not use the fallback wire feature.

## Issue #314 — fallback claims stamp a stale runtime capability

### 2026-11-10 — Feature Design: carry the claim transaction's runtime set

The claim endpoint reads a runner before entering its long-poll loop, while
`LeaseStore.claim_next` re-reads and narrows that capability in the lease
transaction. Return the narrowed runtime set on the internal `Claim` value and
stamp routes from that value, so the packet describes exactly the runtimes the
transaction used to select the job. Apply the same transaction-time snapshot
when a request id replays a live lease: replay preserves the lease and attempt,
but a runtime removed before the replay response is not advertised back to the
runner.

Regression tests force a committed capability narrowing between the endpoint's
read and the store's claim, both for a new lease and a request-id replay, and
assert that the fallback packet contains only the remaining runtime. Rejected:
re-reading capabilities in `_packet`, because that would be a third observation
outside the lease transaction and could disagree in either direction; and
persisting the snapshot, because packet stamping needs the authoritative value
for this response, not a new wire or database contract.

## Issue #310 — source-revocation regression reads runner status

### 2026-11-10 — Feature Design: use the shared computed-status contract

`Runner` is the persisted runner record and deliberately has no `status`
attribute. Runner status depends on both that record and the caller's online
window, so `atc.store.runners.status` is the one shared computation used by
console and setup-facts projections. Update the source-revocation regression
to call that helper with the same 300-second online window already used by the
scenario. This preserves the test's assertion that the retained source audit
row is observably revoked and allows its attachment- and shadow-cleanup
assertions to run.

The repair is test-only: no runner lifecycle, tenancy boundary, lease behavior,
or wire contract changes. Rejected: adding a `Runner.status` property, which
could not honor caller-specific online windows, or dropping the status
assertion, which would weaken coverage of the retained source row.

The documented workspace-root architecture checkout was not available at
in this checkout; this design therefore follows the repository `AGENTS.md`, the
issue contract, and the established runner status API.

## Issue #307 — waitlist migrations collide with main's authoring migration

### 2026-11-10 — Feature Design: preserve main's published migration identity

Refresh the integration work with `main` commit
`44a087ab580641d2f29ba637722478dea487c2d4`, preserving its published
`0019_authoring_profile_ids.sql` unchanged. Renumber the integration branch's
not-yet-published additive migrations in their existing dependency order:
`admissions_project_members` becomes revision 20 and `project_runners` becomes
revision 21. No SQL changes are needed. This produces one contiguous history,
keeps deployed revision checksums stable, and ensures the runner attachment
tables continue to follow the membership tables they reference.

Strengthen the repository migration test to name revisions 19 through 21, so a
future integration collision cannot be hidden by merely restoring a contiguous
numeric sequence with the wrong identities or order. The repository allows
merge commits, so the refresh PR can preserve ancestry from the pinned `main`
commit into `epic/061-waitlist-and-project-members`. Rejected: renumbering
main's revision 19, which would invalidate an already-published migration;
combining either integration migration with revision 19, which would change its
checksum; or editing the loader to tolerate duplicate versions, which would
make schema order ambiguous and readiness unsafe.

The documented workspace-root architecture checkout was not available at
in this checkout; this design therefore follows the repository `AGENTS.md`, the
issue contract, and the migration runner's checksum and readiness invariants.

## Issue #301 — source revocation removes runner attachments

### 2026-11-10 — Feature Design: explicitly remove soft-revoked dependants

Source runners remain as revoked audit records, so the `ON DELETE CASCADE`
constraints from attachments and shadows never run during `RunnerStore.revoke`.
After locking and soft-revoking the source, explicitly delete every
`project_runners` row keyed by its `(workspace_id, runner_id)` source identity,
then delete every shadow runner with the matching source identity, all in the
existing revocation transaction. Keep the source row, credential revocation,
enrollment removal, pinned queued-job cancellation, and live-lease handling
unchanged.

The source-row lock continues to serialize revoke with attach. A claim already
holding a shadow row share lock may finish before its shadow is removed, leaving
its string runner attribution and lease available to the existing expiry and
recovery policy; a later claim finds no shadow. Cover the API reproduction and
the store's multi-project cleanup while proving the source audit row remains.
Rejected: physically deleting the source row, which loses the audit record and
changes source lease semantics, or relying on the foreign keys, which only
cascade on a physical delete.

The documented workspace-root architecture checkout was not available at
in this checkout; this design therefore follows the repository `AGENTS.md`, the
issue contract, and the integration branch's existing attachment and lease
semantics.

## Issue #290 — attached-runner owner mutations return 409

### 2026-11-10 — Feature Design: represent the shadow guard as a conflict

All six owner mutation routes already pass through `_reject_shadow`, and the
application already maps `Conflict` to HTTP 409 while preserving its safe
detail. Raise that existing error type for an attached runner instead of the
generic `Rejected` mapped to 422. Keep the guard after the workspace-scoped
runner lookup so foreign runner ids remain indistinguishable 404s, and keep
the refusal text unchanged so the console still directs the owner to detach
the runner from its projects. A focused route-level shadow regression requires
the exact response body for PATCH, enrollment, drain, control request, control
cancellation, and DELETE, independently of the existing source-revocation
lifecycle coverage.

The documented workspace-root architecture checkout was not available at
in this checkout; this design therefore follows the repository `AGENTS.md`,
the issue contract, and the integration branch's existing error taxonomy.
Rejected: changing the global `Rejected` handler to 409, which would alter
unrelated validation responses, or returning route-local responses, which
would duplicate the same contract across all six mutation handlers.

## Issue #288 — member denial matrix misses a route substitution

### 2026-11-10 — Feature Design: format the member route with its real subject

The denied-route regression discovers every mounted workspace route and formats
each template before asserting that a project member receives 403 with no
database or GitHub side effects. The project-member removal route adds a
`tenant_id` placeholder, but the formatter does not supply it, so the test
raises `KeyError` before exercising authorization.

Format that route with the signed-in project member's tenant ID. This is a
valid subject for the existing project and makes the denial meaningful rather
than relying on a nonexistent target after authorization. The existing 403 and
state assertions then run for the complete discovered matrix. Keep route
discovery dynamic so future owner-only endpoints remain covered. Rejected: a
made-up UUID, which would not exercise a valid membership target, or excluding
the DELETE route, which would weaken the complete denial matrix.

## Issue #291 — setup migration regression assumes one pending migration

### 2026-11-10 — Feature Design: derive the pending migration versions

The setup-turn migration regression first applies migrations 1 through 17, then
verifies that a normal migration run preserves the existing authoring session
and that a second run is checksum-idempotent. Its expected applied-version list
was fixed at `[18]`, so adding migrations 19 and 20 made the test fail before
either preservation or idempotence could be checked.

Keep the historical boundary explicit by retaining the assertion that migration
18 is `authoring_session_kind`, and derive the expected pending versions from
the already loaded migration objects after that boundary. This makes the test
continue to exercise every additive migration while still failing if the setup
migration moves or the migration sequence becomes non-contiguous. Rejected:
updating the literal to `[18, 19, 20]`, which would become stale again with the
next additive migration, or limiting the second migration call to migration 18,
which would no longer reproduce a normal full-schema upgrade.

## Issue #289 — shadow-runner regressions use project records as IDs

### 2026-11-10 — Feature Design: normalize factory results at setup boundaries

`tests.factories.project()` returns a `Project` record, while the runner test
helpers and project membership stores accept project UUIDs. Keep the production
contracts strict and make each affected shadow-runner scenario extract `.id`
when it creates an additional project. This lets the existing claim-isolation,
detach-time revalidation, and shared-concurrency assertions exercise their
intended behavior without changing their coverage or weakening UUID validation.

The repair is test-only: no wire contract, tenancy rule, lease behavior, or
runtime code changes. Rejected: teaching `_noop` or the stores to accept whole
records, which would hide call-site type mistakes and broaden production-adjacent
test helpers beyond their API contract.

## Issue #287 — setup-facts timestamps break member read equivalence

### 2026-11-10 — Feature Design: normalize only the read-time clock

`test_member_reads_only_their_projects` intentionally compares the owner's and
project member's representations so any scope-dependent data difference fails
the tenancy test. The two `/setup-facts` reads are sequential, however, and the
projection correctly gives each request a fresh `read_at`; byte equality can
therefore fail before the test reaches its foreign-project and job isolation
checks.

Keep the production timestamp request-specific. In the test, require both
`read_at` values to be valid timezone-aware datetimes, remove only that field,
and retain exact equality for the rest of the setup-facts response. Every other
project read remains byte-for-byte equal. Rejected: freezing the production
clock (which would make the API timestamp misleading), dropping the whole
setup-facts comparison, or broadly ignoring response differences.

## Issue #296 — configured authoring profiles violate the model constraint

### 2026-11-10 — Feature Design: constrain the stored shape, not profile names

The authoring API now accepts project-configured profile IDs after resolving the
profile to a supported native Claude or Codex route, but migration 0012 limits
`authoring_sessions.model` to the two legacy aliases `fable` and `astra`. Add a
forward migration that replaces that closed enumeration with the API's stable
storage boundary: either `NULL` for a session with no explicit selection, or a
non-empty profile ID of at most 64 characters. This keeps existing legacy alias
rows and default sessions valid while letting the application persist any
configured profile ID it has already validated. Do not edit migration 0012,
because its checksum may already be recorded in deployed databases.

The migration regression test starts from revision 18, records legacy and
default sessions, applies revision 19, and proves that those rows survive and a
configured profile ID can be stored. The existing authoring API route test then
proves configured IDs `a` and `b` persist and queue their resolved providers.
Rejected: enumerating current configured IDs in PostgreSQL, because project
configuration is tenant data and changes independently of schema migrations;
dropping all validation, because the API's 1–64 character storage contract can
remain fail-closed at the database boundary.

## Issue #257 — interrupted epic-body restoration

### 2026-11-06 — Keep the restoration body until its write is verified

FR-012 requires preserving other lines when adding the epic's blocker. Save
the recovery body with the before/written hashes before a restoration PATCH,
so a failed request can resume from durable action progress. A retry checks
history for a landed write; an unlanded restoration retries only while the
current body still matches its saved starting hash. A later human edit leaves
recovery pending instead of overwriting it. Rejected: clearing hash-only
progress when the restoration is absent from history, which can accept the
earlier destructive body merely because it already contains `Blocked-by:`.

## Issue #249 — main is red: release SSH authentication refused

### 2026-10-28 — Feature Design: retry only a proved pre-session refusal

Run 40683060812 at `8759933` completed checkout, packaging, configuration,
OIDC authentication, Cloud SDK setup and the upload through IAP and OS Login.
The release connection then reached the VM's SSH port but OpenSSH returned
`Permission denied (publickey)` with exit 255 before a session opened. The
immediately following journal read signed another certificate, connected
successfully and reported `-- No entries --` for the release unit. Commit
`8759933` changes only board-sweep Python and tests. GitHub Status reported all
systems operational at 11:41 UTC, and its incident history lists no incident
overlapping the 11:50–11:51 UTC run. Verdict: a transient OS Login
authentication refusal, not a provider outage or product regression.

The repository still owns the recurring failure class. Add a release-only
wrapper around `vm-ssh.sh` that retries with bounded backoff only when all
facts prove the remote command never started: OpenSSH returned 255, stdout is
empty, and OpenSSH's local-only verbose log records exhausted public-key
authentication without an authenticated-session marker. Remote stderr cannot
forge that log. Replay all command output and stop after one attempt for every
other failure, including a remote command returning 255, a tunnel failure, or
an ambiguous diagnostic. The release workflow uses this narrow wrapper; the
existing read-only retry remains unchanged. Tests cover success, recovery,
budget exhaustion, decimal budgets, and every no-retry boundary.

Do not rerun the failed workflow: it is a production deployment, which this
job may not trigger. Merging the reviewed repair exercises the normal D90
release path at a new commit. Rejected: a general release retry (could repeat a
mutation after an ambiguous disconnect), retrying every exit 255 (a remote
command may return it), weakening OS Login or host-key checks, and treating
the successful follow-up read as evidence of a GitHub Actions outage.

## example-mail/mail-web#1484 — a push during the first review spent both review rounds

### 2026-10-24 — a review posted after its head moved is feedback, not a round

The PR opened at f672d1d and the coder pushed ccf0200 twenty seconds later,
while the first review was still running. Both reviews posted
CHANGES_REQUESTED 29 s apart, so `reviewer_review_count` saw 2 of 2 before
any revise had answered either, and the coder's real fix (b7cb1f4) was
refused a review and labelled `needs-human` (`pr-review-round-cap`).
An approval on a moved head was already withheld; a request for changes is
still posted, bound to the reviewed commit, because it is the only feedback
when no re-review follows the push. It now carries
`SUPERSEDED_REVIEW_MARKER` and a visible note, and the cap skips reviewer
reviews that carry it. The cap still bounds the review→revise loop: a revise
pushes only after a review is posted, so its re-review sees an unmoved head.

## example-mail/mail-web#1464 — authored stories filed with an inputs manifest implement refuses

### 2026-10-24 — the proposal is validated against the implement-time inputs check

An authoring session for spec 994 wrote `inputs.json` as `{"files":
["research.md", …]}` (no version, bare names, root-level documents). The
proposal validated — `authoring_validate` checked the pin and the anchors
only — so the epic and four stories were filed, and the first story's
implement job stopped at `spec_inputs.resolve` with `inputs.json must be an
object of version and files`, labelling it `needs-human`; every later story
would have done the same. The settle's spec read now also runs
`spec_inputs.resolve` at the pin, the same check implement runs, and a
failure is the proposal rule `spec_inputs: <reason>` in the session's plane
message, so the authoring agent repairs the manifest before anything is
filed. An unreadable manifest (outage, missing App) is a failure too, as an
unreadable spec already is. The filing-time revalidation does not repeat it:
the pin is immutable between proposal and confirm.

## Issue #232 — main is red: CI failed (OS Login certificate)

### 2026-10-20 — Feature Design: preserve certificate-based OS Login

Run 39491351821 at `a05c444` passed lint, all three test shards, coverage,
deployment checks and the upload through IAP and OS Login. The release then
failed before opening a session with `Permission denied (publickey)`, and all
four read-only journal attempts failed identically. GitHub's incident history
has no incident overlapping 20:22–20:31 UTC; the latest
[Actions incident](https://www.githubstatus.com/incidents/8tzbpcnl75jp) ended
at 16:56 UTC on 2026-10-19. Verdict: a real deployment transport regression,
not a provider outage or transient infrastructure failure.

The upload's gcloud client generated the private key and a short-lived signed
OS Login certificate. The new direct OpenSSH helper supplied only the private
key, but this VM requires the signed certificate. Keep the least-privileged
direct IAP transport from issue #230 and add the exact certificate path that
gcloud derives from the configured project, zone and discovered instance id.
Fail before opening the tunnel when that upload artifact is absent or its path
inputs are unsafe. Tests cover the certificate option, missing artifacts and
input validation; the existing tests retain strict host authentication,
single-instance discovery, cleanup and exit propagation.

Rejected: granting the deploy identity broader Compute permissions (the
certificate is already created with its current roles), disabling certificate
or host-key enforcement (weakens authentication), and rerunning the failed
same-commit deployment (the deterministic helper would repeat the failure, and
the release step is intentionally never retried blindly).

## Issue #230 — main is red: CI failed (SSH guest attributes)

### 2026-10-20 — Feature Design: keep the deploy identity least-privileged

Run 39486461851 at `5020a35` passed lint, all three test shards, coverage and
deployment checks. The upload through IAP and OS Login also succeeded, then the
release SSH and all four journal reads failed before opening a session because
`gcloud compute ssh` requested `compute.instances.getGuestAttributes`. The
preceding successful main run used the same workflow and identity; the only
repository changes in `5020a35` were merge-flow Python and tests. GitHub's
incident history has no incident overlapping 19:47–20:00 UTC (the latest
[Actions incident](https://www.githubstatus.com/incidents/8tzbpcnl75jp) ended
at 16:56 UTC on 2026-10-19). Verdict: a real deployment client/environment
contract regression, not a product regression or provider outage.

The upload already creates the one-hour OS Login key and records the VM host
key as `compute.<instance-id>`. Add one local SSH transport helper for later VM
commands: resolve the OS Login username, resolve the instance id with the
identity's existing `compute.instances.list` permission, open an authenticated
IAP tunnel, and invoke OpenSSH with that key, the recorded host alias and
`StrictHostKeyChecking=yes`. The release uses it once; `vm-read.sh` retains its
read-only retry policy by invoking it once per attempt. Tests fake every
external command and cover discovery validation, strict host-key options,
tunnel cleanup, exit propagation and the read retry integration.

Rejected: granting `compute.instances.getGuestAttributes` (a production IAM
change outside this job and unnecessary for the release), passing gcloud
`--strict-host-key-checking=no` (it avoids the read by weakening host
authentication), pinning an old Cloud SDK (defers the same compatibility
failure), and rerunning the failed deploy (it would repeat a mutating
production release without a repair).

## Issue #158 — validate, confirm and discard a proposal (spec 042 US4)

### 2026-10-11 — V042-1: rule names the contract does not list

`contracts/turn-result.md` names no rule for a spec pin in another repository,
an epic's integration branch, a non-dense `index`, a non-boolean `human` or a
non-string body. The validator reports them as `spec_repo`,
`items[i]: bad_integration_branch` (not `epic/NNN-<slug>`, or not the pinned
spec's directory name) and `items[i]: invalid_json` (the other three); every
other failure uses the contract's names. Rules without an item (`invalid_json`
for a missing or empty `items`, `too_large` past 101 items, the `spec_*`
names) are reported bare. A standalone item or an epic naming a `parent`, and
a story whose parent is not an epic, are `parent_not_epic`. Without a pin,
each item that names an anchor is `items[i]: spec_missing` (the no-spec
fallback); with one that is unreadable at its sha, `spec_missing` is bare.

### 2026-10-11 — V042-2: the size budget line and redaction

The contract's line is `upper bound <= N`; the public skill writes
`upper bound N <=300`. Both are read from the `## Size budget` section (the
number right after `upper bound`), and the number must equal
`size_upper_bound`. A missing section, a missing line, or a mismatch is
`size_budget_missing`; a matching bound past 300 is `size_over_300`. Titles and
bodies that `redact_text` would alter are `redaction_would_alter` on the plane
too, so no planned payload carries a token shape.

### 2026-10-11 — V042-3: filing plan details

`confirm(svc, ws, …)` takes the workspace's `AuthoringStore` as `ws`. It
re-validates the stored proposal against the spec read at its sha before
moving to `filing`, refuses (`Conflict`) when the proposal changed between
that read and the locked transition, and records `confirmed_by` on the
session's column. Order per epic: the epic's `issue`, one `branch:<repo>`
per repository of its non-human stories that still lack an issue (keyed on
the epic's index: `authoring:<sid>:<epic>:branch:<repo>`), the stories'
`issue` (P0 and P1 first, then proposal order; S4.2 says "P1 first" and P0 is
the more urgent); then standalone items' `issue`; then every `link` (stories
in plan order, then standalone items naming blockers), so both ends of each
link exist before it runs, whatever the proposal order; then one
`authoring:<sid>:merge` when a spec is pinned (no merge in the no-spec
fallback). The spec is read only for a well-formed pin of the project's
control repository. A body line the agent wrote that disagrees with the item
(another `Integration branch:` or `Spec:`, another item's
`Autop-authoring:` marker) refuses confirmation: the plane never rewrites
the agent's text and never files a line that contradicts the plan. Bodies get the epic's
`Integration branch:` line (not for `human: true` items, which have no
branch), `Spec: <repo>@<sha>:<path>#<anchor>`, one `Blocked-by: owner/repo#N`
per external blocker, and the marker; a blocker inside the proposal has no
number when its blocked issue is planned, so the `link` payload carries the
index and its handler (US13) writes that line and the native link. A body over
60 KiB after the appends refuses confirmation (`items[i]: body_too_large`).
Discard clears the session's spec pin (its commit is on the branch it
deletes, so a later no-spec proposal must not inherit it) and puts that sha in
the deletion payload, so the handler (US13) can keep a branch a newer turn
already pushed to. Two epics of one spec share one integration branch per
repository: it is planned once. Discard's deletion key carries the proposal's turn job
(`authoring:<sid>:delete:<job>`): a session can discard more than one
proposal. Follow-up for US13: a second confirm re-plans with the same keys,
so a permanently failed row must be re-armed (`outbox.rearm`) by the handler
side for the retry to run.

## Issue #155 — authoring sessions store (spec 042 US1)

### 2026-10-11 — A042-1: columns inferred; `data-model.md` was not readable

Only spec.md, plan.md and tasks.md were staged, and the control repository is
outside this job's token, so `data-model.md` could not be read. The columns
follow the spec's Key Entities, FR-001…FR-008 and the store signatures of
plan §US1: the creating and confirming account and a person message's author
are tenant ids (`created_by`, `confirmed_by`, `author_id`, `ON DELETE SET
NULL`, since `account_id` already means a GitHub organisation id on
`projects`); `spec` is the pin as `{repo, sha, path}` (`Session.spec_pin`
renders `repo@sha:path`); `filing` is `{items: {"<index>": {issue | error}},
merge}`; `turn_seq` names the person message a live turn answers; message ids
are UUIDs. Should data-model.md differ, a later story's migration aligns it.

### 2026-10-11 — A042-2: the state machine and the store's transactions

`transition` refuses a move outside both the caller's `from_states` and the
FR-004/S4 machine: `open|failed → turn_queued|closed`; `turn_queued|turn_running
→ open|proposed|failed`; `turn_queued → turn_running`, `turn_running →
turn_queued` (a lost lease re-queues); `proposed → filing|open`; `filing →
filing|filed`; `filed` and `closed` are final. Creation is audited as
`authoring.created`. `record_turn` is the `→ turn_queued` transition; the other
`record_*`/`set_pin` calls change no state and write no audit row. Each method
takes an optional `conn` so a later settler can join its transaction. JSON
columns are capped at 512 KiB (the turn-result limit), messages at 1–65,536
bytes in the store and in a CHECK.

## Issue #164 — CI shards the suite (spec 043 US1)

### 2026-10-11 — S043-1: the shard count reaches pytest through the step's env

T003 puts `PYTEST_ATC_SHARD_COUNT: ${{ env.PYTEST_SHARDS }}` in the `tests`
job's `env`, but GitHub Actions does not offer the `env` context to
`jobs.<id>.env` (only `github`, `needs`, `strategy`, `matrix`, `vars`,
`secrets`, `inputs`), so the workflow would fail validation. The line moves,
unchanged, to the `Run shard …` step's `env`, where the workflow `env` is
readable; `PYTEST_ATC_SHARD: ${{ matrix.shard }}` stays on the job (the `mv`
step reads it too). The single constant is still `PYTEST_SHARDS`.

### 2026-10-11 — S043-2: `pytest.ini` changes in its comment only

T009 lists `pytest.ini` among the byte-identical files while T008 and FR-010
ask for one comment sentence in it. The comment is added; `addopts` is
unchanged, which is what FR-007 protects.

### 2026-10-11 — S043-3: the hook test runs real pytest in a subprocess

T006 suggests a `pytester` run, but `pytester` is a plugin that would have to
be enabled from a top-level conftest or `pytest.ini` (unchanged here). The
test collects three small real modules (`--co -q -n 0`) in a subprocess
through the real `tests/conftest.py`, with and without the two variables, and
asserts the `N/M tests collected (K deselected)` line, that the three shards
partition the run, and exit code 4 for one variable alone. The subprocess
drops inherited `PYTEST_ATC_SHARD*` variables, since CI runs the test inside a
shard. Each shard also prints `shard I of N` in pytest's report header.

### 2026-10-11 — S043-4: `tests/test_ci_images.py` follows the job rename

The plan lists two workflow-text test modules, but `tests/test_ci_images.py`
also pins the `python` job (its job list, the mirror pre-pull and the
`postgres:17` image line). Its assertions now read the `tests` job, the job
list gains `coverage` and `lint`, and the image line may carry `-c` settings
after `postgres:17`.

### 2026-10-11 — S043-5: shards deal tests, not files

T001 assigns whole files, balanced by item count. The PR's first CI run
(38128417530) collected 882, 880 and 883 items, yet the pytest steps took
336.5 s, 162.7 s and 187.4 s: 2.07× and over SC-002's four minutes. Per-test
cost differs by file (about 0.95 s in `test_outcomes.py`, 1.46 s in
`test_api_v1.py`, 0.25 s in `test_epic_release.py`), and the greedy split put
`test_outcomes`, `test_epic_routing`, `test_api_v1` and `test_verdicts` in one
shard. The spec's edge case asks for the fix in the assignment: `assign` now
takes the collected node ids and deals them round-robin in sorted order, so
every file is spread across all shards and shard sizes differ by at most one.
It costs nothing: each shard already collects (imports) the whole tree, and
the suite has no module-scoped fixtures. Still pure and deterministic for a
collection, as xdist requires.

### 2026-10-11 — S043-6: the shard-count check is a script

The `coverage` job's missing-shard check moves from inline YAML to
`scripts/ci_coverage_shards.sh` so `tests/test_ci_sharding.py` runs it: no
shard data at all (no `coverage-data` directory), one missing shard, and all
present (scenario 4). It treats an absent directory as zero files.

### 2026-10-11 — S043-7: the test harness signs App JWTs with loaded keys

With the shard count fixed at three (Q4, FR-001), run 38129024761 still took
330 s for its longest pytest step and 382 s from the first shard's start to
the gate (SC-002's 240 s, scenario 8's 360 s). A duration profile of the
whole suite with branch coverage on this host showed fixture setup at 663 s
of the 1009 s spent in phases of 50 ms or more, and most of `World`'s setup
in `load_pem_private_key` (about 26 ms each, six per `install_all`): the
plane hands the App's PEM text to PyJWT, which parses and validates the RSA
key on every JWT, and every test builds a fresh app that mints its tokens
again. `tests/fakegithub.py` now also keeps the generated key objects
(`SIGNING_KEYS`) and `Harness` passes those when the run is a CI shard
(`harness.plane_keys`, keyed on the same `PYTEST_ATC_SHARD*` pair as the
hook); PyJWT signs with either form, so no plane code changes.
`tests/test_canaries.py` overrides `api` to keep PEM text in the plane, so
its key-material canary is still one the plane holds, and
`tests/test_github_apps.py` keeps signing from PEM. Measured with the loaded
keys everywhere, the local four-worker run with branch coverage went from
213.7 s wall / 583.6 s user CPU to 129.0 s / 295.5 s, same results (2636
passed, 17 skipped). That is outside SC-005's ±10 % for the local gate,
which this story leaves out of scope (Q1: CI only), so a local run keeps
signing from PEM; making it the default everywhere is proposed as a
follow-up that re-pins SC-005.

### 2026-10-11 — S043-8: measured numbers and rejected levers

FR-010 asks control's `specs/043-atc-ci-pytest-wall-clock/DECISIONS.md` to
record these; this job cannot write control, so they are recorded here and
proposed for that file in the PR.

Before (single `python` job at `e774980`, run 38124033975): job 16 min 11 s,
pytest step 929.9 s, 2614 passed and 2 skipped; the spec's 27 green runs took
299–920 s (median about 530 s) for the pytest step alone.

Pull request runs (pytest step per shard from the Actions step API; critical
path from the first `tests` job start to the `Coverage gate` step's end):

| Run (head) | Split | Items 0 / 1 / 2 | pytest s 0 / 1 / 2 | Ratio | Critical path |
|---|---|---|---|---|---|
| 38128417530 (`9d1179a`) | whole files | 882 / 880 / 883 | 338 / 164 / 189 | 2.06× | 393 s |
| 38129024761 (`26b5340`) | per test | 885 / 884 / 884 | 330 / 263 / 322 | 1.25× | 382 s |

Every shard ran two xdist workers. Combined coverage equals the base single
job's: 14701 of 15897 statements, 92.4766 % of lines (0.000 pp). The run
after S043-7 is in the PR body.

Local (this host, four workers, branch coverage, PostgreSQL 17 with
durability off): 213.7 s / 583.6 s CPU with PEM signing, as the local gate
still runs; 129.0 s / 295.5 s with the loaded keys CI's shards use.

Rejected levers: a fourth shard (Q4 and FR-001 fix three); more xdist
workers on a two-core runner (recovers only the idle fraction); larger paid
runners (excluded); cheaper coverage (on Python 3.13 branch measurement
forces the C tracer, and dropping branches or moving to 3.14 changes the
gate); `pytest-split` with a committed durations file (a new dependency and
a file to keep fresh); whole-file assignment (S043-5, 2.06× on run 1);
caching the loaded key in `atc/github/apps.py` (plane code, out of this
story's scope, and each test's fresh app would still load it once per App).

## Epic #115 — finalize: `project_audit` takes protocol 19

### 2026-10-11 — R035-1: the spec's 16 was taken on main; the audit is 19

The contract (`contracts/audit-packet.md`) and US2 name `PROJECT_AUDIT = 16`,
but main released 16 to spec 027 (`GIT_IDENTITY`, also the floor), 17 to
spec 023 (`HUMAN_FOLLOWUPS`) and 18 to spec 029 (`RUNTIME_AUTH`) first.
Keeping 16 would offer `project_audit` to every runner on main's range
(16–18), none of which has the executor: each would abandon the job. So the
merged range is 16–19 and `PROJECT_AUDIT = 19`, the next free version; the
audit packet's `min_protocol` is 19, and a runner at 16–18 negotiates what it
offers and never sees the kind (queued audits wait, as `prepare_repo` did at
3). Contract for the sibling: the runner's 035 release must declare
`PROJECT_AUDIT = 19` and `PROTOCOL_MAX = 19` on top of its main's 16–18
(`GIT_IDENTITY`, `HUMAN_FOLLOWUPS`, `RUNTIME_AUTH`); its epic branch still
says 16.

## Issue #116 — the audit configuration (spec 035 US1)

### 2026-10-10 — S001: `ProjectConfig` lives in `projectconfig/__init__.py`

Plan §US1 item 2 and T002 place the `audit` loader and `audit_floor()` in
`policy.py`, but `ProjectConfig` and its loader (`parse`) are in
`atc/projectconfig/__init__.py`, where `prompt_appends` is loaded too. The
`audit` key is read there through `schema.validate_audit`, and `policy.py`
holds the default (`AUDIT_FLOOR = "S2"`, beside `JOB_TIMEOUT_SECONDS`, which
`implement_timeout()` reads the same way). Same behaviour, no second home.

### 2026-10-10 — S002: save refuses only what `agents.flows.audit` names

FR-003 refuses an audit runtime "no Autop runner executes". Kimi, Copilot,
unknown runtimes and every backend were already refused by `validate_llm`.
Gemini is a runner runtime, but the audit route refuses it (plan §US1 item 3),
so `validate_llm` also reports an explicit `agents.flows.audit` Gemini runtime
at save, as it does for `retro`. When `agents.flows.audit` is present,
`route_problems` also checks the audit route it resolves to (`audit_error`:
claude or codex, no backend, and no codex `extra_args`, which could unsandbox
the analyst as retro's could). It likewise reports a
non-claude/codex fallback in `agents.flows.audit.fallback_profiles` and an
`agents.flows.audit.routing.cheap` overlay (ignored: the audit runs no cheap
tier, FR-001).

The *resolved* audit route and an *inherited* fallback chain are not checked at
save: the issue preserves every other flow's validation, and a config that
never mentions the audit (for example Gemini defaults with a claude `retro`
override, or a defaults-level Gemini fallback that implement opts out of) must
not start failing its next save. For those, `flow_route` refuses the primary
(`audit requires a claude or codex runtime`, shown by the routing endpoint)
and skips the fallback, so the audit never runs on a runtime its primary
route refuses. Each fallback tier gets the same reasoning fill as the primary
(FR-002).

### 2026-10-10 — S003: an explicit `thinking: none` is kept

`DEFAULTS["*"]` carries `thinking: "none"`, so the resolved budget alone cannot
tell "unset" from "explicitly none". US1 scenario 2 lets values configured
under `agents.flows.audit` win, so the plane fills `think-hard` only when
neither the project nor the root `flows.audit` layer for the resolved runtime
(nor, for a fallback tier, the profile itself) sets `thinking`; an explicit
`none` there stays 0. A project or root `defaults.thinking: "none"` names no
audit flow, so it does not block the fill (US1 scenario 1, FR-002). Rejected:
counting the defaults layers as configured — a project that set
`thinking: none` for its coding flows before the audit existed would run the
audit with no reasoning. Codex effort has no default, so only an absent (or
blank) effort is filled with `high`.

## Issue #107 — spec 032 US2: a project may wait for its control repo's coverage

### 2026-10-10 — S001: refusals answer 422, not 409

T010 expects 409 for an uncovered product repo and for a resume while the
control repo is uncovered. Both are `Rejected` in the store, which the app maps
to 422 today ("today's message" for product repos is already a 422 in
`test_project_rules_reject`, and the `ownership_lost` resume refusal is 422).
Kept 422 so the new refusal matches its sibling; the tests assert 422.

### 2026-10-10 — S002: resume and switch rules read live coverage

`update_project` refuses any resume to `active` while the (possibly new)
control repo is not covered by all three Apps, not only one whose stored reason
is `control_repo_uncovered`: a manually paused project would otherwise resume
into a state the next sweep pauses again. A stored reason that is stale (the
repo became covered before a delivery arrived) resumes normally. A switch of
`control_repo_id` re-applies the rule: uncovered → paused with the reason,
covered while paused for that reason → active; a manual pause stays.

### 2026-10-10 — S003: coverage never resumes past lost ownership; one lock per org

`reconcile_workspace` resumes only while the workspace still owns the
organisation (`workspace_orgs.role = 'admin'`), so a project paused for
coverage before ownership was lost never resumes while it is lost; restoring
ownership runs the coverage rule in the same transaction, so a project
resumed from `ownership_lost` whose control repo is uncovered waits again with
the coverage reason. A manual resume is likewise refused while the workspace's
role on the organisation is not `admin`, whatever the stored reason.
Reconciliation takes a per-organisation
`pg_advisory_xact_lock` first (also taken by the ownership rule before its
project writes): two concurrent deliveries that each add one of the last two
Apps would otherwise each miss the other's uncommitted rows under READ
COMMITTED and leave the project waiting, which the sweep (active projects
only) would never repair. Project creation and update take the same lock
before they read coverage (update before its project row lock, the order a
delivery's reconciliation uses), so a create racing the completing delivery
cannot stay paused.

### 2026-10-10 — S004: the plane's pause reasons are reserved

A tenant PATCH that pauses with `control_repo_uncovered` or `ownership_lost`
is refused (422, "reserved for Autop"): the coverage and ownership rules lift
those reasons by themselves, which would turn a manual pause into one the plane
resumes (S2.3: "a project paused for any other reason is untouched"). A
tenant pause may not replace either reason either: that would turn a plane
wait into a pause nothing lifts, or let an `ownership_lost` project resume
through a two-step PATCH. Lock order: every writer takes the coverage lock
before its `workspace_orgs` and `projects` row locks (`link_org`,
`set_org_role`, `_check_binding`, `update_project`), so the order cannot
invert. A delivery that resumes projects re-plans `prepare_repo` jobs for
their workspaces after it commits, as a resume request does.

### 2026-10-10 — S005: the sweep re-reads coverage from GitHub (pre-review)

Plan §US2 and T011 reconcile the sweep against stored installation facts,
which a lost delivery leaves covered, so S2.6 ("lost coverage without any
delivery reaching the plane") could never be caught. `sweep_due` now first
re-reads each active installation of the three Apps on the project's
organisation (`flows/coverage_sync.py`): `GET /app/installations/{id}` with
the App's JWT for its status and authoritative `repository_selection` (a 404
records it `deleted`, a `suspended_at` records it `suspended`, as their lost
deliveries would), then `GET /installation/repositories` for its repos. It
replaces the stored facts and reconciles the organisation in one transaction,
as an `installation` delivery would. Any other refused read keeps the stored
facts and holds the sweep (logged; the next sweep reads again). The write locks each installation row and skips
one whose `updated_at` moved since the read, so a delivery handled meanwhile
keeps its newer facts. An ownership restore (`set_org_role`, through
`tenancy.record_role`) that resumes coverage-paused projects re-plans
`prepare_repo` jobs after it commits, like a delivery's resume.

## Issue #125 — claim-time statuses on the built head (spec 037 US1)

### 2026-10-10 — S001: C51's superseded exit now posts `error` on the old head

C51 (runner#45) posted nothing when a `ci_fix` found the PR had moved on
before the fix ran, which left the claim's "working…" pending on whichever
head the executor resolved. The claim now pins that pending to
`packet.head_sha`, and the superseded exit posts `error` there ("PR head moved
before the fix ran; superseded by <7 chars>"). The new head still gets
nothing, the refund and the `skipped` state are unchanged, and the job note
stays `CI_FIX_SUPERSEDED_NOTE`. This is the approved change recorded in
control `specs/037-orphaned-status-finalize/DECISIONS.md`.

### 2026-10-10 — S002: how the resolver reads a status without a sha

T002's resolver counts a status of the job's kind without a sha as landing on
the built head only when the report's last view of the PR's head
(`remote_head_after`, else `remote_head_before`) names it. Such a status is
now pinned to the built head before it is planned, because the PR can move
between the report and the action. A report that names no head (legacy
reports, `credential_invalid`'s deliberate "retrying" pending) pins it too:
counting it as landing elsewhere would put a second status on the built head
that overturns the settle's own, which FR-006 forbids. A status the report
saw on another head stays on the current head, and the built head gets the
job's ending.

Every other terminal state follows FR-004 as pinned: a succeeded ending with
no status of its own (`ci_rerun.settle`'s "rerun already scheduled", a
successful report without a run) ends the built head's pending with
`failure` and the job's note. A legacy packet without a head keeps its own
exits on the current head (spec §Edge Cases); one that posts none ends the
pending on the head its claim event recorded (`status_sha`), resolved when
the action runs, after the claim's own status in the job's group. A lease
that expires after a cancel request ends the pending as an operator's cancel
of a queued job does (`expire_leases(on_cancel=outcomes.cancel_hook)`).

## Issue #127 — the pull-request snapshot read (spec 037 US3)

### 2026-10-10 — S001: no API table in AGENTS.md; the route goes in Layout

T015 asks for the new route in "the API table in atc/AGENTS.md", but that
file has no API table: routes are listed in prose under the Layout's
`atc/api/` entry. The closest faithful reading is to name
`GET …/projects/{project_id}/pulls` there, and `pr_snapshots` under
`atc/store/`, rather than invent a one-row table. The read adds a
`full_name, pr_number` tie-break after `captured_at DESC` (plan.md §Design US3
orders by `captured_at` only) so equal capture times page deterministically;
FR-012's newest-first order is unchanged.

### 2026-10-10 — S002: the project's repositories include its control repository

plan.md §Design US3 joins `pr_snapshots` to `project_repos` only, but a
project's control repository need not be in `project_repos`, while
`intake.projects_for_repo`, `pending_queue` and `epic_routing` all treat
`{*repo_ids, control_repo_id}` as the project's repositories, so the merge
pass can record snapshots for control-repository PRs. FR-011's "the project's
`pr_snapshots` rows" therefore reads `project_repos` UNION the project's
`control_repo_id`, both halves restricted to the caller's workspace and the
resolved project; the T014 signature is unchanged. Found by the self-review
(`/code-review high`).

## Epic #14 — control spec 023, integration

### 2026-10-10 — The analysis moves to protocol 17; the range is 16–17

Main released spec 027 first: 16 is now `GIT_IDENTITY`, and `PROTOCOL_MIN`
rose to it. The plan says to take the next unused number, so merging main
into the epic moves `HUMAN_FOLLOWUPS` to 17 and the range to 16–17; the US2
entry below ("takes protocol 16") is superseded. A runner at 16 commits as
the plane's identity and never receives an `epic_human_followups` packet
(`min_protocol` 17), so this plane deploys before or after the runner. The
runner's US3 branch still names 16 for the analysis and must move to 17, on
top of its own 027 floor of 16, before its release; until then the analysis
stays queued, waiting on "a runner at protocol 17 or later".

### 2026-10-10 — A single-repository epic is analysed too

Review of PR #145 (US2 AS1): the entry "Only the coordinated release set is
analysed" below is superseded. A single-repository `epic_finalize` (no
`epic_repo_id` in its packet) records its one-member set
(`human-followups:<epic ref>`, `single`) as pending in the settle, or the
lease reconcile, that publishes its release PR. Recording it there covers
the sweep, the issue-closed webhook and the console dispatch alike.
`human_followup_jobs.retry` reads a `single` record while the epic is open
as well as after its `Closes #N` closed it, with the release flow's own
member read. The same key and frozen bundle apply, and a merge before any
sweep still queues the analysis.

### 2026-10-10 — An absent body field is incomplete evidence

GitHub answers `"body": null` for an empty description, which is an empty
source. A response without the field, or with a non-text value, refuses the
bundle (`body-missing` for a release PR, "read without its body" for the
epic). It is never read as an empty body that could settle as a complete
`[]` analysis (US1 AS3).

## Issue #76 — control spec 023, user story 2

### 2026-10-09 — The analysis takes protocol 16

`atc/protocol.py` was at 1–15 (spec 020 took 15 after the plan's 1–13
reading), so the next unused version is 16: `HUMAN_FOLLOWUPS = 16`, and the
range becomes 1–16. The runner's US3 bump must name 16 too; until it ships,
`packet.min_protocol` keeps every runner from claiming the job, and the
console's queue shows it waiting on "a runner at protocol 16 or later".

### 2026-10-09 — Each member's base is the one the release flow read

The plan says the authorized target is the release flow's own (currently the
default branch) and never one read from text. `epic_release._state` already
accepts a release PR only into a non-`epic/` base; it now also returns that
PR's `base` (the merged PR's `base.ref`, the open row's `baseRefName`), and
the analysis job's release identities and idempotency key use it. The US1
exact read then refuses a PR whose live base differs.

### 2026-10-09 — A waiting record carries a closed epic's release set

`rule_finalize_epic` never fires for a closed epic, so the release flow
cannot queue its analysis. `human_followup_jobs.observe` keeps a
workspace-scoped `retry_state` record (`human-followups:<epic ref>`) naming
the branch and members until a job exists; every sweep `retry` re-reads the
members of each such record whose epic is closed and whose card is still on
the board. An open epic's set stays the release flow's own, so an open epic
the release flow holds (`needs-human`, a refused set) waits with it, and the
release flow's own error in the analysis is a sweep note, never a stopped
release. Off the board, nothing is read.

### 2026-10-09 — Only the coordinated release set is analysed

The plan names `epic_release.py` as the reader of the release set; a
single-repository epic (`epic_finalize` without a sibling branch) never
reaches it, and its one release PR closes the epic itself, so it gets no
analysis in this story. Covering it needs a release-set read of the single
final PR outside the coordinated flow: proposed as a follow-up in the PR.

### 2026-10-09 — A finished analysis is never re-run

`epic_human_followups` is not in `followups._REPLACE_TERMINAL`, and the
console's re-run refuses it ("a post-release analysis runs once per release
set"): a re-run would only return the same finished job by its key.

## Issue #75 — post-release follow-up source bundle (control spec 023, US1)

### 2026-10-09 — S001: an epic pin without a story anchor; build_context inputs

An epic's `Spec:` line may pin the feature's `spec.md` without implement's
`#user-story-N` anchor. `human_followup_context` reads the first `Spec:` line,
appends a placeholder anchor when it has none and passes it through
`implement.resolve_spec(..., spec_only=True)`, so the control-repo/plain-path/
exact-SHA trust check stays implement's own; a `Spec:` line that still does
not parse, or names another repository, or whose `spec.md` is unreadable,
refuses the bundle. The first `Spec:` line that parses as a pin (any `#…`
fragment dropped) is used, as implement uses its first match. An epic
without a `Spec:` line is allowed.

`build_context` takes the release set as `{repo, pr, base[, head]}` per member
(`base` is the target the existing release flow authorized; `head`, when the
release set knows the open PR's head SHA, must match). US2 wires the caller.
The 100-comment limit counts kept sources across all threads; each thread
is read until it passes 100 comments (at most two 100-comment pages), so a
single thread above 100 refuses even if some of them are machine-status
notes. Machine-status comments are bot-authored comments
carrying a known plane status marker (release table, deploy blockers, CI
rerun, review continuity/abort, mention refusal, policy hold);
any other bot comment (a Coder hand-off, a pre-review or partial-review note,
an escalation with an appended review-request explanation) stays as a
substantive source. PR reviews and inline review comments are not
conversation comments and are outside this bundle (FR-001 names PR bodies and
discussion comments).
A refusal returns one note of at most 500 characters naming repositories,
numbers and reasons, never source text.

## Issue #109 — main is red: CI failed (Docker Hub rate limit)

### 2026-10-10 — S001: an infra flake; pull Docker Hub images through mirror.gcr.io

Run 37989805603 (8858685) failed before any repository code ran: the `python`
job's `postgres:17` service and the `deployment-checks` Caddyfile check
(`caddy:2`) both got Docker Hub's `toomanyrequests: You have reached your
unauthenticated pull rate limit`, and `deploy ATC` was skipped. githubstatus.com
lists no incident overlapping 20:51 UTC on 2026-10-09 (the latest Actions
incident was resolved on 2026-10-07), and the five previous main runs passed.
Verdict: a transient infra flake (third-party registry quota on shared runner
IPs), not a regression.

The job did not rerun the failed run: its token cannot (`gh run rerun` answers
"Resource not accessible by integration"), and a passing rerun releases
8858685 to production, which the task forbids touching. As in #72, the fix
removes the failure class instead. `scripts/ci_docker_mirror.sh` sets the
runner's Docker daemon `registry-mirrors` to `https://mirror.gcr.io` (kept
first, any existing mirrors and daemon keys preserved), restarts it, and fails
the job unless `docker info` reports the mirror. Both jobs run it before any
pull, so the daemon asks Google's mirror first and falls back to Docker Hub
on a miss. PostgreSQL moves from a service container to a `docker run` step,
because service containers start before any step and cannot use the mirror;
it is still `postgres:17` by its Docker Hub name, like `deploy/compose.yml`.
Its health check now goes through TCP (`-h 127.0.0.1`), so the image's
socket-only init server does not count as ready. Merging the fix runs main CI
again and deploys through the normal D90 path. `tests/test_ci_images.py`
keeps every job's Docker pulls behind the mirror step.
Follow-up (run 37991918410): the daemon mirror was active but a miss fell
back to Docker Hub and hit `toomanyrequests` again, so the script now also
pulls the images each job names from `mirror.gcr.io/library/<image>`, tags
them with their Docker Hub names, and only then falls back to Docker Hub
(three attempts).

Rejected: a Docker Hub login (a new CI secret for a read of public images);
retrying the pulls (the quota window outlasts a job); naming
`mirror.gcr.io/library/postgres:17` on the service (no Docker Hub fallback,
and a second routing mechanism); rewriting the production Dockerfile and
`deploy/compose.yml` image names (the VM pulls from its own IP and has never
been rate limited).

## Issue #83 — workspace sweep history (spec 024 US2)

### 2026-10-09 — S001: additive read; the project routes stay byte-for-byte

`GET /workspaces/{id}/sweeps` is a new store helper (`atc/store/sweeps.py`)
and route. The project history route keeps its own query, its `LIMIT 20` and
its `started_at DESC` order (no id tie-break), because S2.4 requires both
existing project routes to keep their response unchanged. The spec says "no
schema", so no `(workspace_id, started_at, id)` index is added: the table is
bounded by the 30-day sweep retention, and an index is a follow-up if the
read shows up in latency. The `report` is the stored payload as-is (FR-005
"existing report"), not a summary projection.

## Issue #72 — main is red: CI failed (deploy verification SSH)

### 2026-10-08 — S001: transient OS Login refusal; retry only read-only VM steps

Run 37797439300 (1bef2ce) passed `python` and `deployment-checks`; in `deploy
ATC` the upload, release and journal SSH sessions all succeeded and the journal
shows `Deployed 1bef2ce…` with healthy containers. Only the final verification
SSH, about 3 s after the journal step, got `Permission denied (publickey)` (exit
255). `https://api.autop.dev/readyz` then answered `ready` with build 1bef2ce,
and githubstatus.com lists no incident overlapping 15:02–15:16 UTC (the latest
Actions incidents were resolved on 2026-10-07). Verdict: a transient OS Login
key refusal, not a regression. The other recent red main run (37682172886) was
an Actions billing block, an unrelated cause.

The job did not rerun the failed run: rerunning `deploy ATC` repeats a
production release (stop, backup, migrate, restart). The task forbids touching
production resources, and production is already serving that commit. Instead,
`deploy/vm-read.sh` retries the two read-only VM steps (4 attempts, 10/20/40 s
backoff, per-step 5-minute timeout) so this failure class no longer reds main.
The next main deploy proves the fix end to end.
Rejected: retrying upload or release (a mutating repeat without
reconciliation); replacing the SSH check with the public `/readyz` build field
alone (it would drop the `deployed-sha` and container-health checks).

## Issue #11 — blocked implementation hand-offs (control spec 005, US2)

### 2026-10-02 — S001: this job delivers the ATC half only

The story is cross-repo (T008–T014: runner prompts, runner hold reader and
publication guards, plus the plane settlement and outbox guards). The job's
credential cannot reach `autop-dev/runner` (`git ls-remote` and `gh` both
answer "Repository not found"), so no runner branch or PR could be made from
here. Delivered: the ATC parts of T010, T013 and T014. Not delivered: T008,
T009, T011, T012 and the runner parts of T010/T014. The plane change is safe
alone: no wire field or subtype changes, and it only reads the runner's
existing `paused-on-question` report. Rejected: writing the runner half into
this repository, or blocking the plane half on access a job cannot grant
itself.

### 2026-10-02 — S002: built on `f329093`, which the pinned plan did not see

The plan was written against ATC `bedb798`. `main` has since gained `f329093`
(control C9): `atc/flows/implementation_hold.py` (the label / native /
`Blocked-by:` reads), a live re-read of a success report before settle, hold
checks in `_ready`, `_card`, the pre-review builder and the verdict poster, a
new `implementation_blocked` run subtype and `PROTOCOL_MAX = 6`. Two of those
contradict the pinned plan ("no new agent-result protocol", "retain 6 for
service information", "no wire changes in US2"). They are on `main` and are
not this story's to revert; reported on the issue as a spec deviation.

This change keeps that module as the one hold reader and adds what the plan
still asks for on top of it. `atc/flows/implement_holds.py` is therefore only
the outbox guard (`Held`, `guard`), not a second copy of the reads.

### 2026-10-02 — S003: a pause report settles `needs_human`, whatever else it carries

`outcomes_implement._settle` treats `run.subtype == "paused-on-question"` as a
blocked hand-off before any publication branch: card In Progress → Blocked,
job `needs_human`, note = the runner's `result`. A deliberate correction of
the core, which settled it `succeeded`.

- `run.ok` is no longer required: the plan reuses this subtype for every
  confirmed hold, and a hold confirmed after a failed run is still a hold.
- A `pr` in the report is ignored: a held run over an existing draft plans no
  label, ready, reviewers, card-ready or pre-review.
- The exact-SHA recovery (`packet.recover`) ends the same way for both held
  subtypes, with no `implement-worktree-recovery` escalation: a person already
  owns the hold, and the plane never adds a second one.
- `suppression.on_terminal` is unchanged: an "unchanged" hand-off is still
  charged and recorded. Lifting a hold (a label removed, an answer posted)
  changes the issue half of its fingerprint, which re-arms the pick.

The settle stays pure: no GitHub read inside the store transaction.

### 2026-10-02 — S004: where the outbox guard runs and what it does

The settle carries the worked issue (`payload.hold_issue`, an explicit key so
no other planner's `issue` field is ever hold-gated by accident) on the
pre-review `enqueue`, `ready`, `reviewers` and `card-ready` actions.
`actions.execute` reads that issue's holds after the existing ownership /
project / repository scope checks and immediately before the handler, with
the action's own installation token.

- Confirmed hold → the row is `failed` with the cause in `last_error`, for
  best-effort kinds too (`reviewers` and `card` would otherwise record it as
  done). A failed row skips the rest of its group. Before, a held `ready` was
  `skipped`, which let `reviewers` run.
- Unknown read → `pending` again on the outbox's existing schedule (30 s ×
  attempt, `MAX_ATTEMPTS`), then `failed` like a confirmed hold.
- On the final failure the outbox plans a group of its own (`held:<action>`):
  the worked card In Progress → Blocked. As an outbox row the move is retried
  through a GitHub outage, which a direct call after the terminal record
  would not be.
- An exhausted unknown read has no hold a person can see, and a Blocked card
  with no machine blocker would get the sweep's unrelated "freeform blocker"
  explanation. So that group starts with one `implement-hold-unverified`
  escalation (`needs-human` plus the cause). A confirmed hold gets no
  escalation: a person already owns it, and the plane adds no second hold.
- The hand-off is planned by `store.finish` (`then=`) in the transaction that
  records the permanent failure, and only when this executor's claim was
  still current: a lapsed claim records nothing and plans nothing, and a
  crash cannot leave the failure without its hand-off.
- For a guarded row the handlers' own checks from `f329093` (`_ready`,
  `_card`) stand down: two reads with different endings (`skipped` or a
  silent Blocked retarget, no retry) could leave a draft with reviewers and
  a ready card. They are unchanged for rows without `hold_issue` (a
  pre-review's publication, an epic finalize, a reconcile), whose groups
  carry unrelated trailing actions this story must not suppress.
- A hold that lands after `ready` already ran fails `reviewers` / the card
  move and blocks the card; the PR is not converted back to draft (the plan:
  an already-ready PR stays under operator authority).

The `status` ("PR opened") and `autop` label actions ahead of them are not
guarded: they state a fact about an existing PR and do not make it
reviewable. The job itself stays `succeeded` (D44: a failed plane action is
visible on the job, it does not rewrite the settle). After the hold is
lifted the existing scheduler re-dispatches the issue and the implement
continues its branch and draft; the stopped group is not replayed.

### 2026-10-02 — S005: the PR targets `main` (superseded by S006)

The plan names `epic/005-execution-completion` as the integration branch. It
did not exist on the remote when `feat/issue-11` was cut from `main`, so the
PR was opened against `main`.

### 2026-10-04 — S006: merged into the epic branch; retargeted

PR #13 now targets `epic/005-execution-completion`, which was merged into
`feat/issue-11` (no rebase, no force-push). The epic brought protocol-9 local
pre-review (`approved_head` on the `ready` and `card-ready` actions, and a
settle that blocks an unapproved published head as
`implement-pre-review-failed`). Combined behaviour:

- The publication actions carry both keys. `_card` checks the approved head
  for every Ready-for-Review move; only its own hold read stands down for a
  `hold_issue` row (the auto-merge had nested the approved-head check under
  that condition, which would have skipped it for every implement).
- A held report (`paused-on-question`, `implementation_blocked`) is never
  read as a failed pre-review: a hold is not a rejected review, and its
  hand-off stays the plain blocked one from S003 rather than a second
  `needs-human` escalation over the person's own hold.

## Issue #5 — attempt timing in the job detail (control spec 004, US1)

### 2026-10-02 — S001: contract §1.1 was not readable; fields follow spec.md

The tasks cite `contracts/job-insight.md` §1.1, but only `spec.md`, `plan.md`,
`tasks.md` and `constitution.md` are staged for the job, and the job's
credential cannot read `autop-dev/control` (GitHub answers 404). The response
shape was therefore taken from the story's acceptance scenarios and FR-001 to
FR-004, which name every field: per attempt `runner_name`, `started_at`,
`ended_at`, `execution_seconds`; on the job `timing` with `as_of`,
`queued_seconds`, `first_started_at`, `ended_at`, `execution_seconds`,
`running`, `heartbeat_at`, `lease_expires_at`. Timestamps are ISO 8601 strings
like every other time in the response; durations are whole seconds, floored,
never negative. Rejected: blocking on a question (no rule in the scenarios is
left open that only a stakeholder could answer). If §1.1 differs, the
difference is confined to `atc/store/timing.py`.

### 2026-10-02 — S002: rules the scenarios leave to the implementation

- `timing.ended_at` is null until the job is terminal; then `jobs.finished_at`,
  and `jobs.updated_at` for a job that ended without one (see S004).
- `timing.queued_seconds` runs from creation to the first claim; without a
  claim, to the job's end when terminal (a job cancelled while queued stopped
  waiting), else to `as_of`.
- `timing.execution_seconds` is null with no attempts, otherwise the sum of
  the attempts' `execution_seconds`.
- `timing.running` is true while any attempt is in an active state, also past
  its lease expiry until the sweep fences it; `heartbeat_at` and
  `lease_expires_at` are the current lease's values only while running.
  Story 3 reads `now > lease_expires_at` as the stale-heartbeat signal.
- Only the lease that belongs to an attempt caps that attempt's time.
- The plane clock is the API process clock (`as_of`), one value per response;
  stored times come from PostgreSQL. A skew between them can only shorten a
  duration to zero, never make it negative.

### 2026-10-02 — S003: lease expiry reads the expiry inside the ending statement

`_expire_lease` sets `execution_ended_at = COALESCE(execution_ended_at,
LEAST((SELECT expires_at FROM leases …), CURRENT_TIMESTAMP))` in the same
`UPDATE` that marks the attempt lost, before the lease row is deleted, in the
caller's transaction (plan A1). PostgreSQL's `LEAST` ignores NULL, so a lease
that is already gone ends the attempt at the current time.

### 2026-10-02 — S004: every terminal transition records `jobs.finished_at`

FR-002 needs "the job's end when terminal". `LeaseStore.finish`, reconcile
and the hand-off flows already wrote `jobs.finished_at`, but three transitions
did not: `complete_attempt`, a lease expiry that ends the job (`exhausted`,
`cancelled`), and `request_cancel` of a queued job. A read-time guess was
wrong for them: `updated_at` moves on a repeated cancel, and the last
attempt's end is not the end of a job cancelled later while re-queued (found
in the pre-PR review). The three statements T106 already edits (plus
`request_cancel`) now set `finished_at` in the same `UPDATE` that makes the
job terminal; `request_cancel` leaves it alone when the job was not queued.
No backfill: an older terminal job without `finished_at` reads `updated_at`.
The other reader of the column, `flows/suppression.py`, takes
`GREATEST(finished_at, updated_at, …)` and is unaffected. Rejected: a
fallback chain in `timing.py` only (wrong in the two cases above).

## Issue #12 — CI-fix completion from observable publication (control spec 005, US3)

### 2026-10-02 — C001: this job delivers the ATC half only

The story is cross-repo (T015–T020: `runner/autop_runner/executor/fixes.py`
and its tests, plus the plane settle). The job's credential cannot reach
`autop-dev/runner` (`git fetch` and `gh` both answer "Repository not found"),
so no runner branch or PR could be made from here; a human task on this
repository asks for that access and tracks the runner half. Delivered: T019, the ATC
tests of T016/T017 and the ATC part of T020. Not delivered: T015, T018 and the
runner tests of T016/T017. Reported on the issue as a spec deviation.

The plane change is safe alone and is the half that closes the diagnosed
fault. There is no wire change, and the plane no longer reads the runner's
`progress` or `status`: a current runner that pushed a fix already reports
`run.ok=true`, a moved `remote_head_after` and a `final_sha` equal to it, and
settles as submitted; the diagnosed report (CLI success, same remote head)
now settles failed. Until the runner half lands, the runner's own exit record
for that run still says succeeded; the job state, counter and commit status
are the plane's. Rejected: writing the runner half into this repository, or
blocking the plane half on access a job cannot grant itself.

### 2026-10-02 — C002: the PR targets `main`

The issue names `epic/005-execution-completion` as the integration branch. It
does not exist on `autop-dev/atc`, and the sibling child PR (#13, issue #11)
targets `main`. This PR does the same rather than create a shared branch from
one child job.

### 2026-10-02 — C003: the predicate, and what a report can no longer do

`outcomes.fix_head` returns the published head only when `run.ok is True`,
the run is not cancelled, `remote_head_before`, `remote_head_after` and
`final_sha` are each a full lowercase hexadecimal commit SHA (40, or 64 for a
SHA-256 repository) matched in full, `after != before` and `after ==
final_sha`. A deliberate correction of the core, which reset on the runner's
`progress` flag and posted `success` / "green" on `run.ok` alone.

- Proven: counter reset, job `succeeded`, status `success` on that exact head
  with the fixed description `fix submitted; CI unverified`, which is also
  the job note. The agent's prose is not copied into either.
- Unproven with a CLI that did not actually report `false` (a success, a
  truthy non-boolean, a missing `ok`, a success report with no run at all):
  job `failed`, the claim charge stays, status `failure` and job note `no
  published fix` (both heads known and equal) or `publication unverified`
  (anything else) — the plane's words, without the runner's `pushed` prefix.
  The turn-cap and cancelled subtypes keep their classification through
  `finish_run`, whatever `ok` says.
- A CLI that reported `false`: unchanged — `finish_run`, the charge stays,
  status `failure` with the run's result, even when the head moved.
- The runner's `status` object and `progress` flag are ignored entirely.
- A failure status carries no SHA: the outbox executor reports on the PR's
  current head, read with the plane's own token, so a commit only the runner
  saw (a local-only `final_sha`) is never named. Before, it named `final_sha`.

`conflict_fix` is untouched: it still resets on `progress`, as the plan
scopes this story to ci_fix.

### 2026-10-02 — C004: review findings left as they are

- The proof is rederived from runner-reported heads, not re-read from GitHub.
  The settle runs inside the store transaction and does no network I/O, and
  the plan asks for revalidation of the existing fields. A check of the
  success status' SHA against the PR head in the outbox executor would be a
  further fence; it is outside this story's two files.
- `after == final_sha` fails a real push that is followed by another local
  commit or a third-party push before the lookup. The spec requires exact
  final-head agreement; the cost is one retained charge.
- A report with no run and a non-success outcome still leaves the claim's
  pending status open, as before.
- `credentials.clear_on_proof` still clears the publication-auth incident on
  the runner's `run.ok` + `run.pushed`. That proof is about the Coder
  credential and is shared by every flow.
- `_conflict_fix` still resets on `progress` (out of scope by the plan), and
  `tests/test_outcomes.py`, already over the ~800-line guide, grows: the
  tasks name that file.
- A third-party push the worktree synced to (before A, after and final B,
  no fix by the agent) satisfies the predicate. The spec defines the proof as
  head movement to the exact final commit; authorship is not among the
  existing fields.
- `LeaseStore.finish` still stores the runner's outcome and raw report on the
  attempt row while the job state is the plane's: a rejected success leaves a
  `succeeded` attempt under a `failed` job. The attempt is the runner's
  record; the runner half of the story corrects what it reports.
- The claim's pending status on the superseded head stays open after a
  submitted fix, as it did when the core posted on `final_sha`.

Fixed from review: a turn-capped run with a truthy `ok` over moved heads
settled as submitted; `fix_head` now refuses both stopped subtypes. The
failure status of a failed or stopped run is now the classified job note
(`finish_run`), so a capped run's own prose is not its description.

Checked against the local runner checkout (`2f6bf6c`, read only): its ci_fix
report always carries `remote_head_before`, `remote_head_after` and
`final_sha` beside a run, and has no run-less success, so no deployed runner
loses a real fix to the stricter settle.

## Issue #6 — runner service information on the attempt (control spec 004, US4)

### 2026-10-03 — S005: service information is protocol 8, not 6 (spec deviation)

The pinned spec (written against `bedb798`, `PROTOCOL_MAX = 5`) assigns the
`detail.service_info` member to protocol 6 with `SERVICE_INFO = 6`. Since then
`main` took 6 for `implementation_blocked` terminal handoffs (control C9) and 7
for the isolated Codex `retro` analyst (control C11), in this repository and in
`runner/autop_runner/protocol.py`. Reusing 6 would make the member legal for
runners already deployed at 6 and 7 that never implemented it, and would
change the meaning of a released version. The closest faithful reading is the
next free version: `PROTOCOL_MAX = 8`, `SERVICE_INFO = 8`, `PROTOCOL_MIN`
stays 1. Every rule of contract §2 holds with "6" read as `SERVICE_INFO`: the
reason `protocol` means "negotiated below 8", and runners at 1–7 behave
exactly as before (FR-014). The task-named tests follow the number:
`test_protocol_range_is_1_to_8` (T404 `test_protocol_range_is_1_to_6`) and
`test_member_dropped_on_other_kinds_and_below_protocol_8` (T404
`…_below_protocol_6`). The runner half (US6) must bump the runner to 8 and
send the member from `SERVICE_INFO = 8`. Rejected: 6 (collides with C9), and
blocking on a question (the spec's intent, "the next protocol version", is
unambiguous). Posted as a `spec-deviation` comment on #6. `main` has since
taken 9 for local pre-review (control C12) with 8 reserved for this change, so
`PROTOCOL_MAX = 9` and `SERVICE_INFO` stays 8; the range test is
`test_protocol_range_is_1_to_9`.

### 2026-10-03 — S006: reason codes for the cases contract §2 leaves open

- Checks run in a fixed order and the first failure wins: `size` (the compact
  UTF-8 JSON encoding over 32 KiB; checked first, so an oversized payload is
  `size` whatever else is wrong with it; a value that cannot be encoded, such
  as a lone surrogate, is `shape`), then a value that is not an object (`shape`), then `version` (an
  object whose `version` is anything but the integer 1, including a missing
  key, `true` and `"1"`), then the remaining `shape` checks, then the null
  rules (`bounds`).
- A boolean, a string, or a fractional or integral float where an integer is
  required is a wrong type: `shape`. A negative or too-large number is
  `bounds`. A non-finite float is `bounds` wherever it appears.
- `rate_date` must match `YYYY-MM-DD` and be a calendar date (`shape`); its
  presence follows `cost.source` (`bounds`).
- Patterns use explicit ASCII classes and `fullmatch`, so a trailing newline
  or a non-ASCII digit fails.
- The snapshot is validated after the plane's existing second-line redaction
  (`atc/redact.py`), which runs on every event before the store. A secret
  shape inside an otherwise valid string is therefore already replaced by
  `[redacted]` (still a legal `model` value), and a string is clipped at
  8 KiB, so `size` is reached only through many strings.
- The contract's "a `detail` event that also carries at least one other
  member" is a runner rule; the plane does not enforce it.
- `kind` is decided before `protocol` (the contract's order): a member on a
  `log` event of a protocol-5 attempt is `kind`; on a `detail` event of such
  an attempt it is `protocol`.
- `service_info_rejected` is plane-reserved from protocol 8 on and on any
  event carrying `service_info`: a runner's own is dropped there, so a
  stored reason code is the plane's bounded value and never sits beside an
  accepted snapshot. At protocols 1–7 an event without `service_info` (every
  event such a runner sends today) is stored exactly as before (FR-014).
- An accepted snapshot equal to the stored one is not rewritten (`IS
  DISTINCT FROM`), so periodic identical resends cause no row churn.

## Issue #7 — the job spend summary in the job detail (control spec 004, US5)

### 2026-10-06 — S007: rules contract §1.2 leaves to the implementation

- `spend.state` is `so_far` whenever the response's `timing.running` is
  true. That is the value S002 defines (any attempt in an active state, also
  past its lease expiry until the sweep fences it), not the contract's "has a
  lease row", so a running job is never reported otherwise. It is the only
  `so_far` case (S008).
- `cost.usd` is `math.fsum` of the stored values, returned unrounded; an
  integral stored `usd` sums to a float. Rounding is the console's (US7).
- `cost.sources` only ever holds `provider_reported` and `rate_table`: by the
  §2 null rule an invocation with a non-null `usd` never has source
  `unavailable`.
- A job whose attempts all stored a snapshot but with no invocation in any of
  them is `partial` with every sum null (not `unavailable`: a snapshot was
  stored; not `final`: `tokens.complete` needs an invocation).
- Snapshots are read as stored: `strip` validated each one before it was
  written, so `job_spend` does not re-validate.
- The spend unit tests use pure attempt rows; `test_spend_states` drives the
  four states through the runner API and the console job detail against the
  disposable database, as the story's independent test asks.

### 2026-10-06 — S008: a job waiting for its next attempt follows §1.2

Contract §1.2 reaches `final`, `partial` or `unavailable` whenever
`timing.running` is false. That includes a job sent back to `queued` after a
lost or retryable attempt, which could read `final` from attempt 1's final
snapshot although attempt 2 will add to it. An earlier revision of this PR
reported such a job as `so_far`; the pre-review rejected that, because a
repository decision does not amend the pinned spec (constitution:
Governance). `get_job` therefore passes `timing.running` unchanged, and a
waiting job reads exactly what §1.2 gives (the lost attempt's non-final
snapshot reads `partial`, tested in `test_spend_states`). Proposed for
control, not applied here: "`so_far`: `timing.running` is true or the job is
not terminal".

## Epic #9 — integrating control spec 005 with `main`

### 2026-10-07 — E001: declared spec inputs are protocol 12, not 11 (spec deviation)

The pinned spec and the epic name `SPEC_INPUTS = 11` with `PROTOCOL_MAX = 11`.
While the epic was open, `main` released 10 for draft-first publication (C15)
and 11 for the cross-repository `epic_finalize` (control spec 012), here and in
`runner/autop_runner/protocol.py`. Keeping 11 would let a runner already
deployed at 11, which stages only the four fixed documents, claim an implement
that declares inputs and run the agent without them. The next free version is
used, as in S005: `PROTOCOL_MAX = 12`, `SPEC_INPUTS = 12`, `PROTOCOL_MIN`
stays 1, and 6–11 keep their released meanings. The runner's epic branch takes
the same numbers in its own merge of `main`. The task-named test follows the
number: `test_declared_input_jobs_require_protocol_12` (was `…_11`), and the
range test is `test_protocol_range_is_1_to_12`. Rejected: 11 (collides with
spec 012), and holding the release on a question (the spec's intent, "the next
protocol version", is unambiguous).

### 2026-10-07 — E002: the merge keeps C15 draft-first and the US2 hold guard

- An implement with a configured pre-review no longer carries C12's
  `pre_review` field (C15); it needs `DRAFT_FIRST`, raised to `SPEC_INPUTS` when
  the pinned feature declares inputs.
- `main` moved the implement's reviewer request into
  `outcomes_pr.obligatory_reviewers`. It now takes the worked issue as
  `hold_issue`, so the request stays behind the outbox's live hold check (US2)
  like the rest of the publication group.
- The outbox keeps both fail-closed paths: a held implement publication
  (`implement_holds.Held`) and an unproven native issue link
  (`pr_linkage.Unproven`, spec 007).
- The US2 tests follow C15: their reviewer case configures no automated final
  review (humans are then requested at ready, inside the guarded group), and
  their local-review cases use a packet queued before C15
  (`_legacy_local_review`). A deleted worked issue now first fails the native
  link ahead of `ready` on the same bound; the group is still never published
  and the card stays In Progress.

## Issue #48 — per-repository automerge configuration (control spec 014, US1)

### 2026-10-07 — R001: the verdict's restricted check adds only repository keys

The plan says the verdict poster's restricted file check "uses the policy's
paths". It does not: it uses the reviewer's own `RESTRICTED_PATH_PATTERNS`
(`review_context.py`), which differ from the policy defaults (no `deploy/**`,
`Dockerfile*`; adds `migrations/*`, `*.pem`). Switching it to the policy's
full set would change today's verdicts (FR-007). The verdict therefore checks
the reviewer patterns plus the object form's keys matching `self.repo`
(`restricted_paths_for(..., shared=False)`); a list-form `restricted_paths`,
or an object with only `*`, adds nothing there, so today's verdicts are
unchanged and a per-repository entry restricts that repository's PR (S9).
The merge decision (`targetmerge`, `evaluate`) uses the full union. Posted on
the issue as a spec deviation.

### 2026-10-07 — R002: messages and shapes the unstaged contract would fix

`contracts/config.md` was not staged and this job cannot read the control
repository, so the messages follow the spec's wording: a rule with a bad
`repos` is dropped with `<scope> ignores automerge target '<base>': repos must
be a non-empty list of repository names` (`… ignores automerge.epic_finalize:
…` for the overlay); a malformed `restricted_paths` falls back to the defaults
with `<scope> automerge.restricted_paths must be a list of strings or an
object of repository pattern to lists of strings; using defaults` (the old
prefix is kept, so existing checks still match). An empty object is valid
(the defaults stand in for `*`). `repo=None` means "no filtering" (today's
behaviour); every production caller passes the repository.

### 2026-10-07 — R003: parser and selection tests live in a new file

`tests/test_projectconfig.py` is already 962 lines (repository limit ~800),
so T001, T002 and T004 are in `tests/test_mergepolicy_repos.py`, under the
task-named functions. T003 extends `tests/test_verdicts.py` and
`tests/test_gates.py` as named.

## Issue #50 — pre-review job state reports the run (control spec 017, US1)

### 2026-10-07 — S001: every pushed repair's head is pinned, at the cap too

Scenario 2, FR-004 and plan step 3 make a pushed repair's head the sequence
head without a reset ("the evidence head is set in both cases"), and the
per-head cap hands an exhausted sequence to a human. Since atc#34 (control
C27) a completed repair's push was not pinned, so a draft at the cap was
released as a moved head and its allowance reset. The pinned spec supersedes
that here: every valid pushed head is pinned, completed or not, so two
pushed repairs spend the allowance and the next pre-review stops at
`needs_human` (`test_completed_repairs_pin_their_pushes_and_exhaust_the_head_allowance`
replaces C27's `test_completed_repairs_each_earn_a_review_of_their_new_head`).
A person resumes the draft by removing `needs-human` as for any capped head.
Only a valid commit ID counts as a pushed head (FR-003); any other
`pushed_sha` keeps the runner-failed retry handling. Rejected: pinning only
below the cap (the pre-review of PR #58 held it resets the allowance at the
cap, against FR-004), and keeping the claimed head as evidence (contradicts
scenario 2). Proposed for control: record that spec 017 FR-004 supersedes
C27's release of a completed repair's push.

### 2026-10-07 — S002: the settler keys on the poster's own withhold

The poster's withheld result for a non-approving verdict also covers a bound
block whose `result` is not `verdict` (`fail_open`, `fix_failed`); it keeps
`fail_job` for those. The settler answers `succeeded` only when the runner
reported `succeeded` and the poster withheld with exactly that result's note
(`verdicts.PRE_REVIEW_HELD_NOTE`) and any repair reported `ok`. A withheld
approval (moved head, hold, linkage), a refused or repeated post, a failed
repair and every `fix_retryable` keep today's `failed` and note. Rejected:
re-deriving the decision from the runner block, which relabelled withheld
approvals as "requested changes" and let refused posts end `succeeded`
(found in self-review).

### 2026-10-07 — S003: one existing lifecycle assertion follows scenario 2

`tests/test_issue_lifecycle.py::test_draft_repairs_require_fresh_approval_before_final_review`
asserted `failed` for exactly scenario 2's completed, pushed repair. The spec
(SC-001/FR-009) did not list it among the deliberate assertion changes; it
now asserts `succeeded`, and its draft, reviewer and fresh-approval checks
are unchanged.

### 2026-10-07 — F001: the spec on pre-review and PR repairs (atc#54, C39)

Issue #54 has no `Spec:` line; its design is this entry. The pre-review and the
five repair kinds ship implement's `spec` object (`resolve_spec(...,
with_inputs=True)`) under `packet.spec`, built by `implement.followup_spec`.
The worked issue is the commented issue (`address_issue_comment`), else the
PR's first closing reference with the `feat/issue-N` head as fallback — the
same issue the reviewer's anchor (`Reads.spec_block`) uses; a pre-review falls
back to the issue `_published` named only when the PR closes none. Its body is read at
build time, so a re-pinned issue ships the new commit. No issue, an
unreadable one, a pull request or no `Spec:` line builds the job as before
(no `spec` key);
a spec or input error raises `Rejected` with implement's bounded
`spec_error` text, so no repair starts. Any shipped spec — the four documents
alone too — sets `min_protocol` to the new `protocol.REPAIR_SPEC = 13`
(`PROTOCOL_MAX` 13): a runner below it stages `spec` only for implement, so
the repair would otherwise run against a missing or stale copy. The runner
half (staging for these kinds, protocol 13) is the separate runner issue;
until it ships, repairs of spec-pinned PRs wait queued for a protocol-13
runner rather than running blind.

## 018-US1 — review approval gate on the plane (issue #52)

### 2026-10-07 — G001: the one problem text the unstaged contract would fix

The pinned `contracts/config.md` is not staged with the spec and is not
readable with this job's token, so the single problem text is chosen here:
`<scope> review.approval_gate must be one of blocking, should, nit or an
object of repository patterns to those; using blocking`. It names
`review.approval_gate` as FR-005 requires.

### 2026-10-07 — G002: colliding object keys are malformed

An object whose keys collide after stripping blanks is malformed (one
problem, `blocking`), like a blank key: the precedence rule could not tell
the two entries apart.

### 2026-10-07 — G003: the gate reads the runner's own findings

The verdict poster checks the gate on the runner's own findings, before the
plane prefixes its scope, remediation or restricted-path text.

### 2026-10-07 — G004: only a non-default gate lowers an `APPROVE`

The poster lowers an `APPROVE` only for a non-default gate. Under `blocking`
(no key) the runner's verdict is posted as before, even beside a parsed
`[BLOCKING]` line such as a round-2 "… FIXED" report: FR-012 (identical
verdicts without the key) wins over a literal reading of FR-006 for the
default gate, and rounds never loop on a reported-fixed blocker.

## Epic #51 — integrating control spec 018 with `main`

### 2026-10-08 — G005: the approval gate is protocol 14, not 13 (spec deviation)

The pinned `contracts/protocol.md` names 13 for `approval_gate` on pr_review,
but `main` released 13 first for the spec on pre-review and PR repairs (C39,
F001), in both atc and runner. Sharing 13 would let a `main` runner at 13
claim a gated review it does not understand and approve past a gated finding,
so the gate takes 14: `PROTOCOL_MAX` 13 → 14, `APPROVAL_GATE = 14`, and a
non-default gate's pr_review packet carries `min_protocol: 14`. Everything else
in the contract is unchanged. The runner's release of the same epic must widen
its range to 14 with the gate on 14 too (its `main` likewise holds 13 for C39).
Either release order stays safe: a plane at 14 negotiates 13 with a `main`
runner, which never receives a gated review; a runner at 14 negotiates 13 with
a `main` plane, which never sends one.

## Issue #60 — the `rerun_failed_ci` plane action (control spec 020, US1)

### 2026-10-08 — S001: contracts read from the pinned control commit

Only spec.md, plan.md, tasks.md and the constitution were staged under
`.autop/spec/`; the tasks cite `contracts/rerun.md` and `contracts/protocol.md`.
Both were read from `autop-dev/control` at the pinned commit `9bb5e3b` (a
local checkout; the job's token cannot read control). Constants, keys,
notes and the escalation shape follow them verbatim.

### 2026-10-08 — S002: the handler lives in `atc/flows/ci_rerun.py`

The plan puts `_rerun_failed_ci` in `atc/actions.py`, which is already past
the ~800-line rule. `actions._rerun_failed_ci` delegates to
`ci_rerun.rerun(ctx, a)`, as `_merge_consider` delegates to `targetmerge`;
the kind is registered in `HANDLERS` and `NEW_WORK` as the task says.

### 2026-10-08 — S003: read-only fences before the permission escalation

contracts/rerun.md §Action checks *Actions: write* (step 1) before the PR,
head, `needs-human` and sequence fences (steps 2–3). That order escalates a
closed, superseded or stale row's PR to needs-human for a rerun that would
never be made. The action checks steps 2–4 first (the runs listing needs only
*Actions: read*) and escalates only when a completed failed run is waiting, so
FR-013's "no request, a note naming the reason" holds for every stale row
and FR-014's escalation is kept for a live one. Posted as a spec deviation.

### 2026-10-08 — S004: claim confirmed before every request; progress saved

Step 5 confirms the claim once before the first request. With up to 100 runs
the lease could lapse mid-loop, so the claim is confirmed before each
request, and each requested run id is saved on the row (`save_progress`). A
retry skips a saved id even when its rerun already failed again, so one
sequence position never requests the same run twice (FR-012).

### 2026-10-08 — S005: a request still unapplied is requested again

A saved request (`requesting`) whose run is still completed with failure at
the saved `run_attempt` was not applied, whether GitHub answered 4xx, 5xx or
nothing: the retry requests it again on the outbox's schedule (FR-012,
US1-S2, US1-S6) instead of escalating `ci-rerun-ambiguous`, which paged a
human for the outage this feature exists to ride out (FR-016, SC-002).
GitHub refuses to re-run a run that is queued or in progress, so a request
that lands late after the retry's own cannot apply a second time (SC-004).
Rejected: escalating every request without a 4xx answer as ambiguous. Only a
run that no longer shows its attempt (gone from the listing, or no
`run_attempt`) still escalates `ci-rerun-ambiguous`, under constitution III
("ambiguity escalates to a human"): requesting it could repeat a rerun that
already ran and failed again.

### 2026-10-08 — S006: the settle's evidence quoting lives in `ci_rerun`

`contracts/rerun.md` §Settle step 8 asks the comment to neutralise evidence
"as `outcome._inert` does"; no such helper exists. `ci_rerun._inert` follows
the escalation evidence's shape (`github.issues._evidence`): redacted, one
line, backticks to quotes, `<` and `@` as entities, inside one code span, so
no mention, tag or forged `<!-- autop -->` marker survives. The escalation
reasons quote the evidence the same way. Protocol: `CI_CLASSIFICATION = 15`,
the expected number (14 is spec 018's on main).
Rejected: importing the private `issues._evidence` across modules.

### 2026-10-08 — S007: note minutes are the delay's whole minutes

The note, status and comment say `in {m} min` with `m = delay // 60`, so the
first rerun reads "in 5 min" whatever its up-to-10 % jitter (US2-S1's note
`rerun 1/6 in 5 min`). Rejected: rounding, which turns 330 s into "6 min".

### 2026-10-08 — S008: rerun rows and comments carry the classifying job

`contracts/rerun.md` keys the rerun row `cirerun:{repo_id}#{pr}:{head}:{n}`
and the comment token by head and position. After a green rollup resets the
sequence, the same head can go red again (a manual re-run): position 1 then
collided with the earlier row (`ON CONFLICT DO NOTHING`) and token, so no
rerun was planned and no comment posted while the note claimed one. Both now
end with the classifying job's id; the action reads only the payload, so
US1 is unchanged. A classification is also accepted only when the remote
heads equal the job's `packet.head_sha` (the head the rerun targets), and
`actions_write` requires an active installation, as the action's context
does. Rejected: a per-sequence generation counter in `retry_state` evidence
(more state for the same guarantee).

### 2026-10-08 — S009: per-job rerun groups; `pending` means a live row

The settle plans each rerun row under
`cirerun:{repo_id}#{pr}:{head}:{job}` instead of the contract's per-PR group: the outbox hands out a group's rows
in order, so a new head's 5-minute rerun waited behind an old head's
80-minute row. `pending` also requires the durable sequence to still name the
row (head and attempt), so a row a green run made stale never skips the
head's next `ci_fix` (it would end "stale schedule" and leave the PR red
with nothing scheduled). Note minutes are the base delay's (S007, refined);
the pending status names the classified head (`sha`), the one the rerun
targets. Scheduling a rerun
retires this PR's still-pending rerun rows (`skipped`, "superseded
schedule"): `pending` found none live for the head, so all are stale, and a
retired row cannot revive when a restarted sequence reaches its attempt.

### 2026-10-08 — S010: a rerun row that fails for good hands the PR off

A `rerun_failed_ci` row whose outbox retries run out (an Actions outage past
about 7.5 minutes) or that GitHub refuses with a 4xx other than 403 ended
`failed` with nothing after it: no rerun ran, so no `workflow_run` event
came, and the pending `Autop / ci-fix` status held the PR unnoticed. Its
permanent failure now plans, in `finish`'s transaction with the sequence
record locked and only while the sequence still names the row, a failure
status and a `ci-rerun-failed` escalation (US1-S6, constitution III).
`finish` takes the hand-off as a function of that transaction for the fence.
A lapsed claim (`Rejected`) still hands nothing off (FR-013).
Rejected: rescheduling the next position (an outage would spend the cap with
no one told).

## Issue #67 — control spec 021, user story 2 (C46)

### 2026-10-08 — A non-UTF-8 scalar secret is refused by id

`contracts/config.md` says scalars are decoded as UTF-8 but lists no message
for a secret that is not. `render_env.py` decoded inside `render` without a
guard, so such a secret escaped `main` as a `UnicodeDecodeError` traceback
whose text quotes the offending byte of the value into the release journal.
The renderer now refuses it as `secret <id> is not UTF-8` before anything is
written, like every other secret check. The contract needs the same line
through a control commit; until then this is the only divergence from it.

## Issue #117 — control spec 035, user story 2 (`project_audit`)

### 2026-10-10 — F035-US2-1: an outage during the automatic audit's profile read

Plan §US2 says a `GitHubUnavailable` while reading `profile/<name>.md` is
`Rejected("GitHub unavailable; try again")` for a manual trigger and "logged"
for the automatic one. The automatic trigger fires once per project, so a
refusal would mean the project never gets its automatic audit. The automatic
build logs the outage and queues the audit without that profile (a missing
profile is "simply absent", S2.4).
Rejected: refusing the automatic job (one outage would lose it for good).

### 2026-10-10 — F035-US2-2: the plane masks opaque runs in a finding's excerpt

T018 plants a 40-character opaque value in the reported findings and asserts
it is never stored. `atc/redact.py` knows credential shapes only; the
opaque-run rule is the runner's (US3 `mask`). The finish route now runs
`audit.mask_report` for `project_audit` reports: every string of the
outcome, keys included (a finding's id, rule or any member the runner adds,
not only the texts that quote a file), has every run of 20+ characters of
`[A-Za-z0-9_+/=-]` that mixes letters and digits replaced with
`[redacted]`. A `sha256:` fingerprint is kept. A finding's `evidence` (an
excerpt) gets the runner's own `OPAQUE` rule instead: every run of 20+
characters of `[A-Za-z0-9_+/=-]`. A finding's repository and path get the
mixed rule per `/` segment, so a real path stays fileable. Titles and
recommendations (the text filed issues show) get the mixed letters-and-digits
rule: plain long words survive, an opaque value does not. The events route
runs `audit.mask_events` for a `project_audit` attempt: every string of an
event's detail gets the same rule before it is stored (a log line can quote
a file); the `service_info` member is kept for its own validation. Other
kinds pass through.
A commit SHA quoted in the report is masked too: losing it is cheaper than
risking a secret.
Rejected: a plane-wide opaque rule in `redact.py` (it would mask commit SHAs
and fingerprints in every stored event of every kind); keeping titles under
the credential redaction only (a planted opaque value reached the outcome).

### 2026-10-10 — F035-US2-3: refusals answer 422, not 409

`contracts/audit-packet.md` §Console use says a refused trigger answers 409.
Every builder refusal (`Rejected`) answers 422 through the app's existing
error mapping (`atc/app.py`), and the console already reads `detail` from
it. The audit keeps that mapping and doesn't add a per-kind status.
The refusal names the live job (`audit job <id> is already queued`) as
S2.3 requires.

### 2026-10-10 — F035-US6-1: the report commit runs in its own outbox group

Plan §US6 has `audit.settle` plan `audit_report` (`audit-report:<job id>`).
Every action of a job's `Plan` shares the group `job:<id>`, and a permanently
failed row there skips the rest of the group. The report is independent of
the filing (spec 035 US6, "independent of the filing"), so `settle` plans it
with `outbox.plan` in the same lease transaction under the group
`job:<id>:report`. A failed filing never skips the report, and a failed
report never skips the filing. The row keeps the job id, so it is still on
the job's action list.
Rejected: appending it to `plan.items` (a refused write would skip the
summary issue, or a failed filing would skip the report).

### 2026-10-10 — F035-US6-2: the public and inactive-Coder reasons are read live

The contract plans `audit_report` only for a private control repository.
That is decided from the packet at settlement, and the summary gets no
`report_path` then. Both conditions can change before the outbox runs, so
`commit_report` reads `github_repos.private` and the organisation's Coder
installation again, and then asks GitHub with the minted token
(`GET /repos/{repo}`): no event updates the cached `private` column when a
repository is made public, so GitHub's live answer decides before anything
is written. A public repository skips the row with "the control
repository is public", and a missing or suspended installation skips it
with "Autop Coder is not installed on the organisation" (S6.3, FR-033). An
active installation whose repository selection leaves the control
repository out skips it with "Autop Coder is not installed on the control
repository", not a token-mint failure.
`audit_report` is in `NEW_WORK`, so a paused project or a lost ownership
skips it too, as the contract's §Outbox actions says of all three kinds.
The Coder token is minted fresh for each write (`fresh=True`, never cached),
narrowed to the control repository and `contents: write`, the permission
Autop Coder already holds for pushes. It is never stored, logged or put in
an event.
Rejected: planning a row for a public control repository only so that it
could be skipped (the contract plans none, and the payload would carry the
report for nothing).

## Issue #118 — control spec 035, user story 5 (audit findings filed as issues)

### 2026-10-11 — F035-US5-1: the job page URL is built at execution

The job page URL in the issue bodies is built when the action executes,
from `ATC_WEB_ORIGIN` (`<origin>/jobs/<job id>`), not passed into
`plan_actions` (T040): the settler has no settings, and the payload keeps
the job id. The bodies are as contracted.
Rejected: threading the settings into the lease settlement only for a URL.

### 2026-10-11 — F035-US5-2: a public control repository withholds every S1/S2

With a public control repository every S1/S2 finding is withheld, also one
below a floor of S1: a below-floor S2 would otherwise be listed with its
path and title in the public summary (S5.3 says withheld findings are
counts per repository only).
Rejected: applying the floor first (it would publish a below-floor S2).

### 2026-10-11 — F035-US5-3: a control-repository finding is filed there

A finding in the control repository itself is filed there (its own
repository); its visibility is the control repository's.
Rejected: treating it as an unknown repository and dropping it.

### 2026-10-11 — F035-US5-4: `duplicate` counts as not planned

`existing` treats a closed issue whose reason is `duplicate` like
`not_planned`; any other closed reason (including none) is a completed one.
An open issue wins over a closed one, a not-planned one over a completed
one; the regression names the latest completed one.
Rejected: a regression for a duplicate (it would refile what a person
already folded into another issue).

### 2026-10-11 — F035-US5-5: the `audit` issue list is paged with explicit params

`GitHubClient.paginate_list` replaces a path's query string with its own
page parameters (httpx), so `?state=all&labels=audit` would have read open
issues of every label; the audit pages with `state`/`labels` params of its
own. `_retro_file` and `_file_issue` pass `state=open&labels=…` the same way
and so read every open issue; their outcome is unchanged (the marker/title
check still filters), left alone.
Rejected: changing `paginate_list` here (outside this story).

### 2026-10-11 — F035-US5-6: the summary's dropped count includes the runner's

The summary's dropped count adds the runner's own `dropped` (findings cut
past 200) to the plane's re-check drops, so the summary says how many the
run lost (edge case "more than 200 findings").
Rejected: the plane's drops only (the summary would hide the runner's cut).

### 2026-10-11 — F035-US5-7: labels are ensured per issue

Labels are ensured per issue, only the ones it carries (`ensure_label`
updates an existing label's colour/description, as the retro filing does).
Rejected: ensuring all seven audit labels in every repository.

### 2026-10-11 — F035-US5-8: model text is flattened and redacted again

Model-written text in titles and bodies is flattened to one line, its
backticks replaced and `@` broken with a zero-width space, so a finding
cannot ping a person or break the Markdown; bodies are redacted again.
Rejected: quoting it verbatim in a code block (a backtick run breaks out).

### 2026-10-11 — F035-US5-9: the board auto-add is on `main` (T046)

Spec 033 US7's board auto-add (atc#111, released by epic atc#100 in
`84d0f8b` "Epic: board provisioning … (spec 033) (#149)") is on `main`, so
this feature adds no card.
Rejected: a card write here (FR-030 forbids it).

### 2026-10-11 — F035-US5-10: the summary reads what each action recorded

The summary names the issue each `audit_file` recorded: its result carries
the target repository (`repo`) with the issue number, so a finding
redirected to the control repository at execution, even onto an earlier
run's open issue there, is listed where it is (FR-029). It names the
report's path only when the job's `audit_report` row is `done`; a skipped
or failed report is not named, and while that row is pending or running
the summary waits (`_Defer`: pending again in 30 s, the claim's attempt not
counted, bounded by the report row's own attempts). The summary issue is
never edited, so it is filed once both are settled.
Rejected: resolving the issues from GitHub's issue lists by fingerprint
(an earlier run's issue in the control repository was missed) and naming
the planned report path (a report that never committed was advertised);
a counted retry (the summary could exhaust its attempts before a retrying
report settled).

## Issue #103 — control spec 033, user story 6 (F033-3)

### 2026-10-09 — The fake board already carries Status; no test-support change

T033 asks to extend `tests/fakegithub.py` "when not already so". The fake
board (`tests/fake_plane.py`, mixed into `FakeGitHub`) already answers
`BoardMeta`/`BoardItems` with each card's Status, writes Status through
`_board_write` (recorded in `graphql_writes`) and exposes `fake.card(...)`
to read it, so the US6 tests use it unchanged.

### 2026-10-09 — One helper for both moves, kept in `intake.py`

The two plans share `plan_issue_card` (dedup
`<step>:<delivery>:<project_id>:<repo_id>#<n>`,
group `intake:<delivery>`, in `Work.apply`'s transaction): 19 counted lines
with the finalize guard below, against the 14–26 budget. `intake.py` was
already past ~800 lines (807) before this change; the plan names it as the
place, so it grows to 839 rather than splitting the module in a story that
does not own that refactor.
Known interactions left as follow-ups, all outside US6's scope: a reopened
issue whose linked PRs are all merged returns to Todo and the sweep's
`rule_close_merged` closes it again (the core behaved the same with GitHub's
built-in "reopened → Todo" workflow on); the existing P0 claim's dedup key
still omits the project, so of two projects of one workspace sharing a
repository only the first one's card is claimed.

### 2026-10-10 — The card-move dedup key carries the project

The outbox key is unique per workspace, so a key of delivery and issue alone
let the first of two projects sharing a repository suppress the second
project's move and leave its board unchanged (FR-022). The key now includes
the project id; each project's board gets its own Done or Todo move, and a
redelivery still plans nothing.

### 2026-10-09 — A failed epic-finalize read keeps the Done move

`maybe_finalize_epic` runs after the Done move is planned. Its builder
re-raises a non-404 `GitHubError` (for example a 403 on the integration
branch), and `handle` then clears every plan of the project, so a closed
card in Ready for Review or Blocked would stay there and no sweep rule moves
it. The `closed` branch now catches that error, notes it and keeps the card
plan; the finalize itself stays fail-closed (the sweep re-checks each poll)
and an outage (`GitHubUnavailable`) still answers 502 for redelivery.

## Issue #126 — control spec 037, user story 2

### 2026-10-10 — The orphan finaliser reports only rows it newly planned

T008 says `_orphaned_statuses` returns "the finalised contexts". It returns
the contexts whose outbox row this evaluation inserted: once a head's
`orphan:<repo_id>#<n>:<head>:<kind>` row exists (done, or skipped for a
missing *Commit statuses: write*), a pending GitHub still reports is
evaluated as usual (`checks-pending:<context>`) instead of returning the
same `wait:orphaned-autop-status-finalized` on every pass, so the snapshot
says what actually holds the PR. S2.1's "a second evaluation plans nothing
new" holds either way. The job and plane-action checks share one query in
one transaction; the rerun check reads `retry_state` in the same one.

### 2026-10-10 — The finaliser acts on every open reactive PR; re-checked at execution

FR-007 names "an open reactive PR", so a draft one and one of a project
whose `credential-invalid` incident is open are finalised too (an earlier
draft of this PR excluded both; the pinned spec does not). The finaliser
acts only on `StatusContext` nodes whose state is `PENDING`: a check run
named `Autop / revise` belongs to another provider, and an `EXPECTED`
required context was never posted. FR-007 and FR-009 also hold when the
outbox row executes, not only when the merge pass planned it: every
`Autop / ci-fix` / `Autop / revise` status action posts under one advisory
lock per PR and kind (`targetmerge.orphan_fence`), and under it the
orphan's row re-checks that no job of the kind is live, no other status
action for the PR and kind is still to post, and GitHub still shows the
context `pending` on the head. A job's outcome landing after the rollup read
and a claim's pending planned after the finalisation therefore both win.

### 2026-10-10 — Orphans before policy; a fence-skipped finalisation re-arms

FR-007's "every merge evaluation of an open reactive PR" includes a project
with automerge disabled and an epic child refused for its base, so
`targetmerge.consider` finalises orphans before either early return, and the
sweep plans `merge_consider` for every open reactive PR whatever the
automerge policy (a disabled policy then returns `disabled`). For SC-002 a
finalisation that its execution-time fence skipped (an owner live, a rerun
sequence live, or the context not pending) does not consume its per-head
dedup for good: when a later evaluation finds the context still pending and
no owner, `outbox.rearm` puts the same row back to `pending` as the last
step of its group. A skip by the executor itself (no *Commit statuses:
write*) is not re-armed: it would only skip again.

## Issue #77 — control spec 023, user story 4

### 2026-10-10 — The attempt cap is the job's lease `max_attempts`; gates.py is unchanged

T024 names `gates.py` for bounding retries. The analysis key is not
replaceable (`followups._REPLACE_TERMINAL`), so no sweep recreates a
terminal analysis and no pre-run gate is reached again; the runner reports
a failed analysis as retryable and effect-free, which the lease store
requeues up to the job's `max_attempts` (3). Only the terminal failure — or
a succeeded report the plane rejects — reaches `human_followup_results`,
which fails the job and plans one `comment_once` on the epic per release
set (token = bundle digest): no `needs-human`, no hold. A plane-side
rejection is not retried: the runner already validated the same report, so
a second run would most likely be refused the same way.

### 2026-10-10 — Identity is epic, target and normalized title and steps

The stable identity hashes the lowercase epic ref and target repository,
the NFKC, whitespace-collapsed, casefolded title and the whitespace-collapsed
steps; the citation is kept on the action but not hashed, so the same
action cited twice collapses to the first. The dedup key
`human-followup:<project>:<identity>` keeps one filing per identity across
analyses of the same epic. A target must be a repository of the bundle (a
release repository or the epic's own, as the runner offers) that is still
the project's repository or control repository in its organisation.
The `file_epic_human_followup` handler is US5's; until it lands on the epic
branch a planned row fails as an unknown action kind.

## Issue #78 — control spec 023, user story 5

### 2026-10-10 — A filing retries on the outbox's bounded schedule, then hands off on the epic

`file_epic_human_followup` is never best effort. A GitHub or board failure
puts the row back to `pending` (`retry_in`, up to `MAX_ATTEMPTS`) rather
than failing it, and the issue number is saved with `save_progress` right
after create/find, so a retry repairs the body lines, labels, native epic
dependency and Blocked card on that issue instead of filing another. A
refusal (foreign target or epic, no ATC coverage, or the executor's own
scope check finding the repository gone) fails the row — each identity is
its own outbox group — and, like a used-up budget, plans one `comment_once`
on the epic per identity under the claim's fence. The worked issue is never
marked `needs-human`.

### 2026-10-10 — The marker lookup is `human-task`-labelled and all-state

A closed marker match is the identity done for good: it is never reopened
or filed again. The listing filters on `human-task` to keep the scan
bounded, so a task whose `human-task` label a person removed *and* that was
then closed is not seen again. Filters travel as `paginate_list(params=…)`
because httpx drops a query string in the path when it adds the page
parameters.

## Issue #79 — control spec 023, user story 6

### 2026-10-10 — The filing row is the pending gate; a done release action ends it

No migration: a `file_epic_human_followup` row with a saved `result.issue`
holds its task (ref = the row's repository + issue) until a
`human_followup_release` row with the workspace-scoped dedup key
`human-followup-release:<project>:<identity>` is `done`; only `done` ends the
gate (see the next decision for a release that fails). The sweep passes
those refs to `rule_unblock` and `freeform_blocked` as `held`, so neither the
ordinary unblock, the "blockers removed" release nor the freeform
`needs-human` escalation touches them, whatever the label, body, epic or
native blocker says. The webhook's freeform release on a person's
`needs-human` removal (`intake.release_freeform_block`) checks the same gate:
otherwise stripping the blockers, then adding and removing `needs-human`,
would release the task early (a seam outside the tasks' file list, needed for
FR-007). A release is planned only once the filing row no longer
runs (a running filing would re-hold the task). Proof re-reads each recorded
PR live: `merged is True` with `merged_at`, base repository equal to the
recorded repository and base ref equal to the recorded base; the head SHA is
ignored. A merged PR's state and base are final, so the outbox action does
not re-prove them; it re-reads the issue (closed → left closed), removes the
pending label and moves the card to Todo only from Blocked, under the live
claim, and is `RETRYABLE`.

### 2026-10-10 — A failed release keeps the gate; at most three generations, then an operator

A release action that failed or was skipped for good does not end the gate:
it left the pending label or the Blocked card unfinished, and a gate that
ended there would hand the task to the ordinary rules with nothing left to
finish them (FR-007). The task stays held, and the next sweep
plans a fresh generation once the PRs prove merged again (dedup key
`…:<identity>:retry-<n>`, each with the outbox's own `MAX_ATTEMPTS`), at most
`MAX_RELEASES` (3) per identity, so a persistent failure stays within an
attempt cap (constitution IV). Past that the task stays pending and Blocked
with one sweep note asking an operator to fix the cause and requeue the
newest release row; its `done` ends the gate. Rejected: ending the gate on
`failed`/`skipped` with the error left on the action row — it releases the
task with its label or card in an unknown state, and a person's later edits
could then unblock it before the release was ever completed.

### 2026-10-10 — After release, ordinary blocker rules apply again

Once released the task is an ordinary Blocked/Todo card. If its epic is
still open at a later sweep (the release flow closes it after every release
merges), `rule_block_todo` may hold it Blocked again until the epic closes,
and the ordinary unblock then moves it back. The gate itself never moves a
card twice.

### 2026-10-10 — Retention keeps the gate; the question resume checks it

The filing row is the gate, so the 90-day prune of finished plane actions
skips a `file_epic_human_followup` row with a saved issue until a release of
its identity is `done` (a failed one keeps it), and a `human_followup_release`
row while its filing row exists (otherwise the gate would read as unreleased and plan another release). The
question-label resume webhook (`intake.question_resume`) refuses a pending
task too: a person stripping its labels and toggling `blocked-on-question`
must not start an implement run on it.

## Issue #136 — control spec 040, user story 1 (C50 and C28 narrowed)

The proposed decisions (the round cap hands the draft to review, C50
narrowed; the cap's reviewer request runs on `epic/*` bases, C28 narrowed)
are recorded in control `specs/040-pre-review-cap-ready/DECISIONS.md`.

### 2026-10-10 — The hand-off's `ready` gates its group

Spec FR-002/S5 assume that a skipped action skips the rest of its group. The
outbox skipped the rest of a group only after a `failed` action; a `_Skip`
(the `ready` action's hold, link or claim refusal) ended that row `skipped`
and the group continued. The hand-off's `ready` now carries `gate_group`:
its skip skips the card move and the reviewer request, and a closed PR is a
skip rather than success for it. Other groups keep today's rule. Rejected:
a `hold_issue` payload (it would plan the implement publication's Blocked
move and fail-closed escalation, outside this story).

### 2026-10-10 — The quote is redacted at twice the clip bound

`redact_text` with `max_len = PRIOR_CONTEXT_MAX_BYTES + 1` cuts first with
its own `…[truncated]`; a redaction that shortens the text then leaves it
under the clip bound, so the plane's clip marker never shows. Redaction
reads `2 × PRIOR_CONTEXT_MAX_BYTES` (still "at least + 1") and `rubric.clip`
announces the cut. The card move also carries `reviewed_pr`, so its native
link proof names this PR (as the approval path does).

### 2026-10-10 — The quote source is often empty on a pre-reviewed draft

T002 names the source of the quoted findings: the Reviewer App's PR reviews
through `latest_reviewer_verdict`. A local pre-review keeps its findings in
run evidence without a PR review or comment (`verdicts._Poster.pre_review`,
C15), so on a draft that was only pre-reviewed the comment usually says
`NO_FINDINGS_LINE`; it quotes findings only when the Reviewer App posted a
changes-requested review on the PR (e.g. a final review before a re-draft).
Implemented as specified; quoting the latest pre-review attempt's stored
`pre_review.body` instead is a follow-up for control (a spec change).

## Issue #91 — control spec 027, user story 1 (commit identity)

### 2026-10-09 — The deploy renderer requires `ATC_CODER_BOT_USER_ID`

The plan names `.env.example` and the RUNBOOK for the new required setting,
but production env is rendered from GitHub variables (C46). `release.sh`'s
`serve.preflight()` would already refuse a missing value before the old API
stops; it also joins `render_env.REQUIRED`, so the refusal comes first,
names the GitHub variable, and nothing on the VM is rewritten.
`rehearse.sh` and CI.md carry it too. The operator step is therefore `gh
variable set ATC_CODER_BOT_USER_ID -R autop-dev/atc --body 334160847` (the
VM env follows on the next deploy). Rejected: documenting it only (the
deploy would fail at preflight with a less direct message).

### 2026-10-09 — A claim without the Coder App is refused before its lease

`_packet` resolves the default identity from the Coder App's settings, and
it runs after `claim_next` committed the lease. On a plane without the Coder
App (no bot to default to) the claim now answers the existing fixed 503
(`AppNotConfigured`) before a lease is taken, instead of a 500 that strands
a leased job until it expires. Production always configures the App.
Rejected: omitting `git_identity` (the runner would abandon every job one by
one) and inventing a bot address without the user id.

### 2026-10-09 — Tests below the floor assert the 426 or fabricate the state

With `PROTOCOL_MIN = 16` no runner below 16 registers or claims, so the
tests that exercised a feature gate by claiming at an older version now
assert the 426, and the planner and event-strip paths that read a stored
version (`runners.protocol`, `attempts.protocol`) set it directly, as a
runner or attempt from before the deploy would have it. The test harness
negotiates the plane's version and reports every project repo cloned, since
registration at 3 or later plans `prepare_repo` work. `test_seam` skips when
the sibling runner checkout cannot negotiate the plane's range (until the
runner's US2 ships protocol 16); CI never has the checkout.

### 2026-10-09 — `git_identity` also refuses control characters and `<` `>`

FR-006 names the newline; the self-review found that NUL, a tab or another
control character, and the angle brackets git reserves around the email,
passed validation and would fail every job of the project at commit time on
the runner (an embedded NUL cannot enter an environment variable). The rule
is widened to every Unicode control and format character, the line and
paragraph separators, and `<` `>`, with the same "must be one line" message
prefix; a name of nothing but the punctuation git strips from an ident
(`.`, `,`, quotes …) is refused too, since git rejects it as empty. Rejected: newline only (a save the plane
accepts must not break every claim of the project).

### 2026-10-09 — `git_identity: null` and lone surrogates are refused

An explicit `"git_identity": null` is a supplied value that is not an object,
so FR-006 refuses it; only a missing key means "use the Coder bot". A lone
UTF-16 surrogate (valid JSON as `\ud800`) has no UTF-8 form and made the
config save fail in PostgreSQL with a 500; it is refused as "must be valid
Unicode text" before persistence. Rejected: treating null as absent (the
owner's save would silently mean something else than it says).

## Issue #88 — control spec 026, user story 2

### 2026-10-09 — `root_epic(strict=True)` raises; an outage on the walk is a 422

T007 allows a keyword flag or a sentinel. The flag raises `GitHubError` for a
non-404 answer, an outage, or a malformed parent (as `GitHubError(200, …)`, the
client's own shape for an unusable 200), so the builder catches one type and
the fail-open callers (`intake.human_task_epic`, `maybe_finalize_epic`, the
sweep) are byte-for-byte unchanged. The builder maps every such failure,
including `GitHubUnavailable`, to the contract's "parent lookup failed"
refusal (HTTP 422), not 502: the contract names one reason for an unreadable
parent chain. The strict walk is bounded to the project's repositories
(`within`), like `epic_routing.root_parent`: a parent outside them is that
refusal before anything of it is read. The issue read follows FR-007 the
same way: a refused read is "issue unreadable", an outage on it "issue read
unavailable", and a label list that is missing or has an entry without a
name "labels unreadable" — never a partial set read as clear. The strict walk
holds every parent it reads to the same rule: a missing label list or an entry
without a name is a malformed parent, so "parent lookup failed", not a parent
without `human-task`. The ATC token is minted before the issue
read; a failure minting it leaves the holds just as unread, so it is the
same refusal ("token unavailable", 422), while the exempt exact-SHA recovery
keeps the 502 on a token or issue-read outage. For the P0
webhook an outage on the issue read is now a refusal note rather than a 502,
as an outage on the parent walk already was.
`test_an_unreadable_issue_ships_a_null_body` asserted the opposite and is
superseded by S2.3 (SC-003). The parent walk is a second walk next to
`epic_routing.root_parent`, as plan.md specifies; merging the two is left as
a follow-up.

## Issue #87 — control spec 026, user story 1

### 2026-10-09 — Escalation text derived from FR-002; the contract file was not staged

The packet staged spec.md, plan.md, tasks.md and the constitution, but not
`contracts/escalation-comment.md`, and the publishing token cannot read
`autop-dev/control`. The runner-reported text keeps the outbox's
`unverified_reason` wording byte-for-byte when no runner is given and, per
FR-002, adds one sentence: ``Runner `<name or id>` ran the attempt; its
recorded cause: `<cause>`. Inspect that runner, check the issue's blockers…``.
A recorded headline that only repeats the sentinel (the runner's own gate sets
`headline` to it) is no cause, so the text says `the runner recorded no
reason` instead of repeating its first sentence; the runner wire carries no
finer cause today, and adding one is a runner change outside this story. The
runner name and the cause are each rendered as one inline code span
(backticks replaced, whitespace collapsed) so runner-supplied text can neither
mention a user nor inject markup into the plane's comment. If the contract's
wording differs, the control contract wins and this sentence follows it.

### 2026-10-09 — The plane-side cause keeps the runner's headline as context

Plan §Contract Changes says the cause is "prefixed" with the plane re-check
when `run.hold_verification == "plane"`. The rewritten run still carries the
runner's own headline (usually a success line), so the cause reads
`the plane's own terminal re-check could not read the holds; the runner
reported: <redacted headline>`, or only the prefix when no headline was
recorded.

## Epic #86 — control spec 026, integration

### 2026-10-10 — Both stories' texts follow the pinned contracts

Neither story could read `autop-dev/control`; at integration the two texts
were checked against the pinned contracts (control `38b91ba`) and the code now
follows them, as the US1 entry above anticipated. The escalation sentence is
``Runner `<name or id>` recorded: <cause | the runner recorded no reason>.
Check the runner and the issue's blockers…``; on the plane's own failed
re-check it is "The control plane's own re-check could not read the holds (no
usable installation token or a rejected read); the runner `<name or id>`
recorded: <cause>." — the contract's "the runner" names the runner, as FR-002
requires, and says "recorded no reason" without a headline. Runner-supplied
text stays one inline code span (formatting, not wording). The build refusal
for a `human-task` root epic starts with the contract's full reason
(`#N belongs to human-task epic <ref> — no new implement run`) and then names
the action, as FR-006 requires. Every unreadable-issue case (no token, an
outage, a body that is not JSON, a missing or partial label list) is the
contract's one `issue unreadable` reason, as every parent-walk failure is
already its one `parent lookup failed`; this supersedes the US2 entry's
"issue read unavailable", "labels unreadable" and "token unavailable".

## Issue #96 — control spec 029, user story 1

### 2026-10-09 — R029-1: the store drops a `failed` runtime from the ready list

FR-002 says a runtime whose login state is `failed` MUST NOT be in the
runner's ready list. The plan relies on the runner leaving it out; the store
now also drops it from `runtimes_ready` before `policy ∩ reported` is
computed and stored. A report can only narrow its own runner (constitution
IV), the claim gate is unchanged, and a runner that already omits the
runtime sees no difference.

### 2026-10-09 — R029-2: an inconclusive check keeps the failure's first-seen time

`normalise` carries `failed_since` from the previous state while the state
is not `ok`, so `failed → inconclusive → failed` keeps the escalation's
first-seen time (FR-003) instead of restarting it; the open escalation was
never resolved in between. `ok` clears it.

### 2026-10-09 — R029-3: at most ten login states, enforced at the request too

`RegisterBody.runtime_auth` is bounded to ten entries (422 beyond, like the
other report lists) besides the store's cut to ten known runtimes. A
protocol-18 runner sends at most the four runtimes of D32.

## Issue #97 — control spec 029, user story 4

### 2026-10-10 — R029-4: the login-fault requeue is created in the terminal transaction

Plan §US4.1 routed the requeue through the outbox's `enqueue`, which builds
the job in a later transaction and can refuse it; FR-017 requires the new
job queued when the terminal transaction commits. `provider_auth.settle`
now moves the faulted row's key to `<key>:terminal:<id>` (as `create_job_in`
does for a terminal row) and inserts a copy of the job (packet, priority,
route runtime, attempt budget) with `packet.auth_faults`, like the lease's
own requeue of a job: no builder or gate runs again, and the runtime gating
at claim is unchanged.

### 2026-10-10 — R029-5: the cap's hand-off for a once-keyed or numberless job

FR-018's "existing label-removal resume paths" rebuild a re-keyed kind from
intake or the sweep, but nothing re-creates an `issue_mention` (keyed once by
its comment). Removing `needs-human` from its issue therefore queues the
stopped mention again under its key (`provider_auth.release`), with no
faults in its packet. A job with no PR or issue (the day's retro) cannot be
labelled or commented on: its third fault opens an open
`provider-auth-fault-cap` escalation on its target (the console's list) with
the same text naming every runner, runtime and line; the target's next
ending that is not a login fault resolves it.

## Epic #95 — finalize: the range merged with spec 027 is 16–18

### 2026-10-10 — R029-6: the floor is spec 027's 16, the ceiling stays 18

The plan keeps `PROTOCOL_MIN` unchanged; main raised it to 16 meanwhile
(spec 027, `GIT_IDENTITY`). The merged range is 16–18: a runner at 16 or 17
negotiates what it offers and reports no login state ("not reported"), one
below 16 drains with 426 as on main. 18 was still free, so the version is
the spec's. The tests that registered at 15 to show "no login state" register
at `RUNTIME_AUTH - 1` (17), and a second runner in the fault-settle tests
reports every project repo cloned, since registering at 18 plans
`prepare_repo` work as it does at 3 and up. Contract for the sibling: the
runner's 029 release must carry spec 027's `git_identity` (runner range
16–18); a runner that advertised 18 without it would negotiate past
`GIT_IDENTITY` and commit as its machine.

## Issue #173 — setup conversations and protocol (control spec 044 US2)

### 2026-10-16 — S044-4: refreshed integration numbers are 0018 and 25

The pinned task text names migration `0011` and expects protocol 21, but the
required integration refresh already contains spec 042's authoring schema as
`0011_authoring_sessions.sql`, and protocol 24 is allocated to project-audit
fetch tokens. This story therefore takes the next free additive migration,
`0018_authoring_session_kind.sql`, and the next free protocol version, 25.
Both changes preserve the task's semantics and the rollout overlap; reusing
either occupied number would make migrations ambiguous or change an existing
wire contract.

The runner half is reviewable as `autop-dev/runner#115`, now merged into that
repository's `epic/044-setup-project-chat` integration branch. Its maximum is
25, and its single reserved interactive loop sends only `authoring_turn`
through protocol 24 and both interactive kinds at 25. Its compatibility tests
cover both filters, the shared lane, and the protocol/flow registration. The
ATC gate holds every `setup_turn` at protocol 25 during the staggered rollout.

### 2026-10-16 — S044-5: generic enqueue refuses both conversation turns

The refreshed spec 042 implementation deliberately refuses
`authoring_turn` in `followups.build`: only the session-locked message path may
build and link a conversation job. US2 applies that same invariant to
`setup_turn`; `followups.build` recognizes it and gives the same refusal,
while `authoring.queue_turn` selects `setup.build_turn_job` under the session
lock. Delegating from the generic outbox path would allow an unlinked turn and
regress the cross-project/transcript protection added after the pinned plan.

## Issue #170 — the setup facts (spec 044 US1)

### 2026-10-11 — S044-1: `repo_tree` answers None on 404 only

T001 says `None` on 404/403 "as `repo_file`", but the contract's error words
tell `not_found` (404) from `unreadable` (403/other) and `unavailable`
(outage). A `None` for both would lose that distinction, so `repo_tree` (and
the one-page `repo_labels` beside it) return None on a 404 and raise
`GitHubError` on any other refusal (`GitHubUnavailable` on an outage); the
facts collector maps the three to the words.

### 2026-10-11 — S044-2: the scaffold reference is None until US9 merges

`contracts/control-scaffold.md` pins the `autop-dev/skills` commit at which
US9 merged; that commit does not exist yet. `SETUP_SCAFFOLD_REF` is defined
in `atc/flows/setup_facts.py` as None (served as `null`) with
`SETUP_SCAFFOLD_VERSION = 1`; US6 sets the commit (and may import the
constants from here rather than defining them a second time).

US9 subsequently merged as `autop-dev/skills@77f8c9655b9bb4f2b07cf63d05b175b8eac18ea3`;
issue #175 pins that merge commit. Later integration-branch refreshes do not
move the scaffold reference.

### 2026-10-11 — S044-3: smaller readings of the contract

`issue_authoring` is not a job kind and `routing.flow_route` has no branch
for it before spec 042 US2, so its route is read with
`resolve.purpose_config` (the protected-purpose policy; its reason is the
`reason`). Revoked runners are left out of `runners` (the contract's four
status words). A board read that fails on an outage carries `unavailable`
as the repositories do; a board of another node id is `not_found`; a closed
board is reported with `closed: true`, not as an error. One mint of the ATC
token happens before any read: when it fails (or no active ATC installation
exists), every GitHub fact carries the word and no read is tried. A failed
tree read skips that repository's labels read.
## Issue #166 — control spec 028, user story 1

### 2026-10-11 — F028-US1a: protocol 20 was free; the spec's number stands

Main's ceiling was spec 035's 19, so `PROTOCOL_MAX = RUNNER_CONTROL = 20`
as the plan says; F028-5 (the fallback to the next free value) is unused.
An empty claim at 20 now answers `control_requested: null`, so
`test_empty_long_poll_times_out_with_no_job` (which claims at the plane's
ceiling) names the key; below 20 the reply is unchanged (S1.9).

### 2026-10-11 — F028-US1b: a registration completes a request at any protocol

T005 passes `execution`/`helper` only at 20 and up. Completion
(`complete_on_register`) runs on every registration: it changes only an
existing non-terminal record, and a manual upgrade to the target (FR-006)
completes the request whatever range the runner advertises.

### 2026-10-11 — F028-US1c: `reason` is cut to exactly 500 after redaction

`redact_text(max_len=500)` appends `…[truncated]` past its bound, so the
stored reason is also cut to 500 characters, as S1.5 says.

### 2026-10-11 — F028-US1d: the runner half is undelivered from this job

This job's publishing token covers autop-dev/atc only. T006, T007 and T009
(runner `protocol.py`, `client.py`, `cli.py` and their tests) are listed as
undelivered in the PR body; a human-task in this repository asks for a
runner-local child issue pinned to the same `Spec:` line. This plane PR is
additive (a runner at 19 negotiates 19 and sees nothing new), so it can
release before the runner, as the plan's release order requires.

## Issue #167 — control spec 028, user story 3

### 2026-10-11 — F028-US3a: the whole index answer is bounded by 10 s

httpx's `timeout=10.0` is per phase, and the read timeout restarts on every
chunk, so a trickling answer could hold the timer tick far past the 10 s in
S3.1. `fetch` streams the body under one deadline (`timeout`) and an 8 MiB
cap. Connect and the wait for headers keep httpx's own 10 s each. This is
about 12 lines over plan §US3.2. The story measures about 130 production
lines (formatter wrapping included), above the 67–105 estimate and within
the issue's 300 upper bound.

### 2026-10-11 — F028-US3b: the fake index sits outside `FakeGitHub.requests`

The index rides the injected GitHub transport (plan §US3.4). It is counted in
`index_requests` and kept out of `requests` and `down`, so existing
assertions on GitHub traffic don't change when a test ticks the timers.
`plane_facts` joins the conftest reset list.

## Issue #171 — control spec 028, user story 4

### 2026-10-11 — F028-US4a: below protocol 20, `execution` and `helper` are unknown

A runner below protocol 20 never reports `execution` or `helper`; the plane
stores NULL/false (US1). Read literally, plan §US4.1's order would tell every
existing container runner at protocol 19 that it "runs on the host", when the
true cause is its protocol. `validate_request` keeps the plan's order but only
applies the host and helper checks at protocol 20 or above, so a protocol-19
runner gets the protocol reason. At 20, a NULL `execution` is "not container"
and gets the host reason, as S4.2 says.

### 2026-10-11 — F028-US4b: an upgrade of an unparsable version is refused

The claim never offers an upgrade to a runner whose build tag is not a dotted
run of integers (US1). A safe request there would wait forever on a runner
that keeps claiming and heartbeating, so `validate_request` refuses it with an
eleventh reason: "this runner's version is unknown; update it on the machine
with `autop runner setup --upgrade`".

### 2026-10-11 — F028-US4d: the drain refusal and the request lock the runner row

The drain check (S4.5) is in `RunnerStore.set_drain`, and the console's
request (S4.1) checks and writes, both under `SELECT … FOR UPDATE` on the
runner. Then a drain and a request cannot both pass their checks at the same
time. Dismissing a terminal record writes an audit row with
`state: "cleared"`. The five reason texts expand the three in S4.6 so each
one names the window: 10 minutes, or 45 for a running upgrade.

## Issue #169 — control spec 028, user story 8

### 2026-10-11 — F028-US8a: protocol 21 was free; the spec's number stands

Main's and the epic branch's ceiling was US1's 20, so
`PROTOCOL_MAX = RUNNER_LOAD = 21` as the plan says; F028-5 is unused.
`test_a_newer_runner_negotiates_21_and_16_to_20_what_it_offers` now offers
22 to see the ceiling.

### 2026-10-11 — F028-US8b: `latest` probes the index per runner and source

T056 names `SELECT DISTINCT ON (runner_id, source)`. Over a day of samples
(2,880 per runner and source) that reads every stored row of every listed
runner on each console poll. `latest` is still one query for the whole list,
but a `LATERAL … ORDER BY sampled_at DESC LIMIT 1` per (runner, source) pair
over a second index, `(workspace_id, runner_id, source, sampled_at DESC)`, so
it reads about one row per pair even for a source with no rows (a runner
without a host helper). The plan's index serves the window read. The answer is
the same.

### 2026-10-11 — F028-US8f: the load samples' retention runs until caught up

Plan §US8.4 adds one bounded batch to `prune`, which the scheduler calls once
an hour; at 240 rows an hour per runner, three runners outgrow one 500-row
batch. `runner_load_samples` is pruned in up to `LOAD_BATCHES` (100) bounded
batches per pass, each its own transaction, stopping at the first short one.
`active_jobs` counts live leases only (`expires_at` in the future).

### 2026-10-11 — F028-US8c: the window is the newest 480, shown oldest first

`series` keeps the newest 480 rows inside the `hours` window and returns
them oldest first. Two sources every 30 s fill 480 in two hours, so a longer
window reads the last two hours until the console needs a thinned series
(US12 draws one hour, 240 rows).

### 2026-10-11 — F028-US8d: every runner JSON carries `load` and `active_jobs`

Plan §US8.6 reads them in `list_runners`/`get_runner` and defaults
`_runner`. The `PATCH`, drain and enrollment answers read them too (one
runner, two queries), so no answer reports a busy runner as idle. A
`cpu` and `disk` are required in a sample, `mem`, `docker`, `hygiene` and
`at` optional; hygiene's `kept` labels pass through `redact_text`.

### 2026-10-11 — F028-US8e: the runner half is undelivered from this job

This job's publishing token covers autop-dev/atc only (autop-dev/runner
answers 404). T054's runner half, T059, T060, T062's runner tests and T065's
`INSTALL.md` are listed as undelivered in the PR body; a human-task in this
repository asks for a runner-local child issue pinned to the same `Spec:`
line. This plane PR is additive (a runner at 20 negotiates 20 and posts
nothing), so it releases before the runner, as the plan requires.

### 2026-10-11 — F028-US8g: the plane half measures about 240 lines

The atc estimate is 93–150. `validate` carries every rule of contract B
(`docker` and `hygiene` included, which US9/US10 post), the formatter wraps
the SQL and the predicates, and F028-US8d/US8f add `_one` and the retention
loop: about 240 changed production lines without comments, blank lines and
docstrings. With the runner half's 68–116 the story passes the issue's 300
upper bound; the runner half lands separately (F028-US8e), each PR under 300.
## Issue #156 — control spec 042, user story 2

### 2026-10-11 — R042-1: the `issue_authoring` route carries no timeout

tasks.md T010 says `timeout_seconds` "as the other flows" (None everywhere
but implement), plan.md says "from the project's job deadline". The route
follows tasks.md and the retro/audit branches: `None`. A turn job's own
wall clock is US3's (`build_turn_job`), which may set it on the packet
without changing this route.

### 2026-10-11 — R042-2: the strong default ignores the implement backend

The unconfigured route takes only the implement route's *provider*: a claude
implement through a backend still yields native `fable` + `think-hard`
(S2.1 "native (no backend)"). Defaults-level cheap tiers and fallback chains
never apply to the chat, configured or not. `DEFAULTS["issue_authoring"]`
also gives an explicit route that names no turns 160 instead of 30. `route_problems` keeps checking
only an explicitly named `issue_authoring` flow, so a configuration valid
before F042-4 stays valid; the default's reason shows on the routing
endpoint and refuses the job when built.

### 2026-10-11 — R042-3: the codex default is `gpt-5.6-sol`, not the bare `sol`

plan.md and T009 name the codex default model `sol`. The runner passes
`model` to `codex exec --model` verbatim, and the plane's alias table and the
runner's tests use the full id `gpt-5.6-sol`, which `normalise_model` reads
as SOL for the D100 check. The default ships the full id, so the route is
"Codex: SOL with high effort" (S2.1) and runnable as written.

## Issue #157 — control spec 042, user story 12

### 2026-10-11 — R042-4: the interactive claim slot is protocol 20, not 19

The spec, plan and tasks (T014, T017) name protocol 19 and `AUTHORING = 19`,
written when both sides stopped at 18. Control spec 035 shipped 19 first (the
`project_audit` kind, `PROJECT_AUDIT = 19`) in `atc` and in `runner`, so a
protocol-19 runner has the audit executor but no `kinds` claim and no
`authoring_turn` executor. The change takes the next version: `PROTOCOL_MAX =
20`, `AUTHORING = 20`; the runner's mirror is `PROTOCOL_MAX = 20`,
`AUTHORING_TURN = 20`. The ranges still overlap (`16–19` / `16–20`): a
protocol-19 runner keeps working and never receives an `authoring_turn`. Every
"19" of US12 reads "20", every "16–18" reads "16–19".

### 2026-10-12 — R042-17: the epic's merge with main takes protocol 23 and migration 0011

While the epic was open, main took 22 (`REVIEW_ARBITRATION`, control spec 045)
and reserved 20 and 21 for spec 028 (runner control, load samples), which
`epic/028-runner-console-upgrade` already uses. A runner of that epic at 20
has no `authoring_turn` executor and no `kinds` claim, so R042-4's 20 would
send it turns it cannot run. The integration merge therefore sets
`PROTOCOL_MAX = 23` and `AUTHORING = 23`. The runner's mirror is
`AUTHORING_TURN = 23`, agreed with the runner epic's finalize. Every "20" of
R042-4 through R042-6 now reads "23". The ranges still overlap (`16–22` /
`16–23`). Main also shipped `0010_review_posts_arbitration.sql` and deployed
it, so the epic's migration becomes `0011_authoring_sessions.sql`. Its text
is unchanged and it is still additive. Epic branches never deploy, so no
database has a version 10 that means `authoring_sessions`.

### 2026-10-11 — R042-5: a turn never counts against the cap, on any path

FR-060 says a filtered claim does not count the runner's jobs against its
cap, that at most one `authoring_turn` runs per runner, and that an
unfiltered claim may take a turn when a regular slot is free. T016 counts
every live lease on the unfiltered path, so on a one-slot runner a turn taken
by the interactive loop first would hold the regular slot for its whole
length, and a runner with two slots could take a second turn through a
regular one. The claim counts live leases in two parts: turns, at most one on
either path, and the rest, which an unfiltered claim compares with
`max_concurrent_jobs`. A runner therefore holds at most N regular jobs and one
turn, as FR-061's N + 1 loops expect. The query also offers an
`authoring_turn` only to a claim negotiated at `AUTHORING`, whatever its
packet's `min_protocol`, so no builder can hand one to an older runner. A
filtered claim negotiated below `AUTHORING` is 422, as is any filter but
exactly `["authoring_turn"]`.

### 2026-10-11 — R042-6: the runner half is a separate child issue

This job's publishing token covers `autop-dev/atc` only. T017, T018 and T020
(`runner/autop_runner/protocol.py`, `client.py`, `worker.py`,
`tests/test_worker_slots.py`, `tests/fakeplane.py`) are undelivered here; a
human-task asks for a runner child issue pinned to the same `Spec:` line,
carrying R042-4's version 20.

### 2026-10-11 — R042-7: every turn ending settles its session (US3)

S3.6 reads "the session is `open` after a cancel or a retryable failure that
still has attempts and `failed` after exhaustion, and the person can send the
next message or retry the last one". A lease requeue would keep the job live
beside an `open` session, and S3.1 refuses a message while a turn is live, so
a turn is never requeued: a retryable failure, an abandon (the lease store
calls the settle for every abandon of this kind), a provider login fault
(recorded on the attempt, never a copy that waits, spec 029 FR-017) and an
invalid credential (its incident recorded as for any job) all end the job
with one redacted `plane` line of at most 500 characters. The attempts are
counted per person message across its turns (`max_attempts` 2): with one
left the session is `open` and the person retries the message or sends
another; once both are used it is `failed` (and may still retry, S11.4). A
cancel is `open`.

### 2026-10-11 — R042-8: an oversized turn result fails in the plane, not with 413

T032 says `complete` refuses a turn result above 512 KiB with 413 so the
attempt fails with a note. A runner that does not handle that answer would
leave the lease to expire, and an expired mutating job goes to
`reconciling`, not to a failed turn. The plane instead settles the report as
`failed` with the note "the turn result exceeds 512 KiB" (S3.8's failure
path, one `plane` message), in the same request. A turn's result is redacted
under its own bounds (`authoring.bound_report`), not the 8 KiB default string
cap, so issue bodies and replies reach validation whole.

### 2026-10-11 — R042-9: the pinned spec is read before the lease transaction

Settles do no network I/O (D44). A `propose` turn's spec is read at its sha
through the Autop ATC installation in `runner_v1._finish`, before
`LeaseStore.finish`, and handed to the settler for that job and pin only
(`authoring.spec_read`); an unreadable spec validates as `spec_missing` and
keeps the session `open`.

### 2026-10-11 — R042-10: the reap also keeps a `failed` session's branch

Research §5 lists `open`, `turn_queued`, `turn_running`, `proposed` and
`filing`. A `failed` session may retry (`failed → turn_queued`, S11.4) on
the same `authoring/<sid>` branch, so the reap keeps it too; only `filed` and
`closed` sessions release their branch.

## Issue #161 — control spec 042, user story 13

### 2026-10-11 — R042-11: the filing handlers live in `atc/authoring_actions.py`

T047–T049 place the five handlers in `atc/actions.py`, already ~1,200
lines; they live in `atc/authoring_actions.py` (as `human_followup_task`)
and `actions.py` only registers them (`AUTHORING` in `HANDLERS`,
`RETRYABLE`, `NEW_WORK`). `NEW_WORK` alone *skips* a paused project's rows,
while T049 asks that they stay queued and run on resume: the authoring kinds
are also `HELD_WHILE_PAUSED`, deferred (not counted, every 300 s) while the
project is paused. The merge prefers a fast-forward ref update (S13.2 "fast-
forward when possible") and falls back to `POST /merges`; `filing.merge` is
`{"branch", "outcome"}` with outcome `fast-forward | merged | already merged
| refused: …`, since `record_filing` stores a mapping.
Issues are created in S4.2 order whatever their blockers (FR-022). A
proposal index has no number before its issue exists, so the `Blocked-by:`
line of a blocker filed earlier is written at create and that of one filed
later by the dependent's link step, once both exist (FR-023, FR-024): it
appends only the missing lines to the body as just read. That edits a body
this filing created moments before, never an existing issue.

## Spec 042 US11: the console API of authoring sessions (#160)

`atc/api/v1_authoring.py` serves `contracts/authoring-api.md`. The entries
below settle what the contract leaves silent.

### 2026-10-11 — R042-12: refusal bodies name their cause

Every 409 carries `error` (`turn_live` with `job_id`, or `state` with
`state`) plus a `detail` line; a content refusal is `422 {"error":
"content", "problem": "empty|oversized|invalid", "detail"}`, where `invalid`
is a NUL or an unpaired surrogate the store would refuse anyway; a route
reason is `422 {"error": "route", "reason"}`, on `retry` as on `messages`.
Rationale: S11.3 asks that the 409 name the live job or the state and that
the 422 name the problem, and the console must tell them apart without
parsing prose. Rejected: FastAPI's default `{"detail": "…"}` alone, which
names neither the job nor the problem in a field the console can read.

### 2026-10-11 — R042-13: a live turn or a wrong state is answered first

`messages` checks a live turn, then the state, then the content, then the
route; `retry` the state, then the route. A signed-out POST is refused by
the Origin/CSRF guard (403) before authentication (401), as on every other
mutating route. Rationale: a message that could never be accepted in this
state should not be refused for its content, so the person fixes the real
cause first; the guard order is the existing `/api/v1` one (FR-029, S11.5).
Rejected: validating the body first (FastAPI's natural order), which
answers 422 to a message that would be 409 once fixed; and a 401-first
order only for these routes, which would make them differ from every other
mutating route the canaries cover.

### 2026-10-11 — R042-14: `filed` and the live turn's runner

`filed` is the first filed epic plus every other filed issue in proposal
order, null until one issue exists; `authoring.live_turn` also returns
`runner_id` so the view names `runner: {id, name}`. Rationale: the list
shows what a session produced without a second read, and the runner is
named as the pinned runner is. Rejected: `filed` from the proposal's kinds
alone (it would name issues not yet created) and a runner name without id
(two runners may share a name).

### 2026-10-12 — R042-15: `filing.merge` from the outcome or the merge row

`filing.merge` maps the recorded outcome onto the contract's enum:
`refused: …` verbatim, every other outcome (fast-forward, merge commit,
already merged, branch gone) `merged`. With no recorded outcome the plane
reads the session's `authoring:<sid>:merge` outbox row: `failed` (its
attempts exhausted, or a permanent error) or `skipped` (an earlier step of
the group failed, or the handler refused) is `refused: <last_error>`; a
pending or running row, or none yet, is `pending` while the session is
`filing` or `filed` (a session is `filed` before the merge, its last step,
runs). A re-confirm re-arms the row, which reads `pending` again. Rationale:
FR-064 asks for the filing result as it is; only the handler records an
outcome, so a row that ended without running it would read `pending`
forever. Rejected: recording a refusal on the session from the executor's
failure path, which adds a session write to the generic outbox `finish` for
one kind; and `pending` until a person looks, which hides a merge that will
never run.

### 2026-10-11 — R042-16: a `needs_human` hold has no console route yet

A turn held `needs_human` has no console route to clear it (the contract
names none): its 409 `detail` says so, and `authoring.clear_hold` is left
for a later story. Rationale: adding a route the contract lacks is a
contract change for control to approve. Rejected: an unlisted `POST
…/clear` route here.

## Issue #188 — spec 045 US3: the ruling is posted and enforced

### 2026-10-11 — D188-1: one migration widens `review_posts.kind` (spec deviation)

The plan says "no schema migration", but `review_posts.kind` carries a
CHECK (`0003_review_posts.sql`) naming `pr_review` and `pre_review` only, so
`REVIEW_KINDS` gaining the kind (FR-010) fails every ruling's post row.
`0010_review_posts_arbitration.sql` widens the check; nothing else changes.

### 2026-10-11 — D188-2: the per-head pre-review reset keeps the row's head marks

FR-012/F045-5 reset the per-head attempt counter `pre_review:{repo}#{pr}`
and "never touch the approved-head and readied-head marks". Those marks and
the decline mark live in that row's evidence, and `counters.reset` deletes
the row, so the settle resets the count and writes the evidence back.

### 2026-10-11 — D188-3: the evidence keeps each ruling's finding id; a runner `head_moved` failure is skipped

The evidence entry gains `id` so the `address_review` ruling note names the
arbitration's own ids ("F2 UPHELD"). A runner failure reporting `head_moved`
ends `skipped` with the moved-head note rather than escalating (spec edge
case "the head moves while the arbitration runs").

### 2026-10-11 — D188-4: the evidence keeps a ruled finding whole; a reason is inert in the comment

The plan clips the evidence's `finding` to 600 characters, but the ruling is
keyed by the fingerprint of the whole (builder-bounded, ≤ 2 000 bytes) text
and the `address_review` builder forwards the stored text: a clipped upheld
finding declined again would fingerprint differently and be arbitrated
again instead of handed to a person (FR-016). The evidence keeps the bounded
text. The arbiter's reason is posted with `<`, `>` and `@` neutralised so a
reason cannot forge a plane marker or ping anyone from the Reviewer App.

## Issue #363 — closed direct stories without a PR

### 2026-11-13 — Feature Design: omit completed no-work stories at release time

A declared direct repository remains a release member while its non-human child
story is open, has a direct PR, or is absent (the last case retains the existing
unused-declaration escalation). When every non-human child in that repository is
closed and has no linked PR, treat the repository as intentionally completed
without work and omit it from the release targets before reporting, follow-up
observation, sibling-table publication, and epic closure calculations.
When every member is omitted, no post-release analysis is pending because there
is no released source bundle to analyze.

Resolve `Release order:` against the declared set first, then remove omitted
members from the resolved order. This preserves validation of the authored line
without letting a valid reference to a subsequently waived member hold the
remaining releases. A closed direct PR is not omitted and continues through the
existing one-time escalation path. Rejected: treating every no-PR child as
omitted, which would prematurely release open stories, or removing the repository
in `_members`, which cannot distinguish an unused declaration from a closed
no-work story and would break all-direct epic closure.

## Issue #388 — Bash 3.2-safe optional SSH diagnostics

### 2026-11-18 — Feature Design: keep the SSH argument array non-empty

Build one `ssh_args` array containing the required connection options and append
the optional local diagnostic flags only when `ATC_VM_SSH_LOG_FILE` is set. The
array is therefore always non-empty when expanded, avoiding Bash 3.2's
`set -u` failure for an empty `"${array[@]}"` while preserving argument boundaries,
certificate refresh before SSH, strict host-key verification, and the remote
command's exit status. Capture the SSH result through an explicit `if` so no
preinitialized success status can mask a failed invocation.

The shell-test fixture explicitly removes an inherited
`ATC_VM_SSH_LOG_FILE` unless a case supplies one, making the no-diagnostics
regression deterministic. Rejected: requiring a newer Bash, because the helper
declares no such runtime boundary; duplicating the full SSH command in two
branches, because the security-sensitive option sets could drift; and Bash's
`${array[@]+...}` compatibility idiom, because a required non-empty array is
clearer and simpler to maintain.

## Issue #427 — repair unsweepable project items

### 2026-11-27 — Feature Design: the board listing defines sweepability

An issue is sweepable only when the complete `projectV2.items` listing contains
its non-archived Issue item with a Status. Both the intake `board_add` action and
epic-finding filing read that board-side view before accepting membership. If
the issue-side view names an item that the board listing omits, or the listed
item has no Status, ATC deletes the suspect item, adds the issue again, and sets
Status Todo plus the issue's Priority under the existing action-claim fences.
An item with a non-empty Status remains a person's state and is left unchanged
by ordinary intake; epic-finding filing still deliberately returns its finding
to Todo as part of finalize's contract.

A finding action whose board repair fails plans one ordinary, deduplicated
`escalate` action against the epic in that sweep while retaining its bounded
automatic retries. The marked explanation and `needs-human` label expose the
unsweepable blocking finding immediately; a final failed row and native blocker
remain as evidence if retries exhaust. Rejected: trusting `issue.projectItems`,
which reproduces the incident; setting fields on a no-Status item without
recreating it, which leaves a corrupt board-side membership untouched; and
waiting for retry exhaustion before escalation, which leaves the newly wired
native blocker silent beyond the acceptance criterion's one-sweep bound.

## Issue #443 — retry a cancelled declared CI gate once

### 2026-11-28 — Feature Design: use the fenced CI-rerun action for cancellation

Classify a declared check separately when every non-skipped matching check run
is completed and cancelled. On the first such observation of a ready PR head,
record position one in the existing per-PR CI-rerun sequence and plan its
durable `rerun_failed_ci` action immediately, carrying the workflow-run id
derived from GitHub's check-run details URL. The action keeps the existing
head, open-PR, hold-label, sequence, action-claim, reconciliation, and
Actions-write fences, but asks GitHub to re-run the whole cancelled workflow
rather than its failed jobs. The PR stays blocked throughout: the existing
merge policy reports
`refuse:checks-failing` for a cancelled check until a green rerun, while the
rerun outbox independently retries it without a human hand-off.

The sequence record is the one-per-head memory: another cancellation on the
same head cannot schedule a second request and instead plans the existing
declared-gate human hand-off. Missing workflow identity, missing Actions-write
permission, or an action that cannot complete also plans that hand-off, whose
reason names the cancelled check. A green delivery ends the sequence through
the existing green-rerun intake path; a new head starts fresh. Truly absent,
failed, pending, skipped-only, and draft checks retain their current behavior.
Rejected: treating cancellation as a new retry subsystem, which would duplicate
the existing lease and race fences; and re-running every cancelled workflow on
the head, which could spend unrelated CI and cannot prove which workflow owns
the declared check.

### 2026-11-28 — CI repair: assert the existing cancelled-check verdict

The PostgreSQL shards exposed four new test cases that expected `wait` for
a cancelled check, although the existing merge policy treats cancellation as
`checks-failing` and returns `refuse`, including on draft heads. Correct the
exact verdict assertions and retain the rerun, deduplication, no-hand-off, and
green-merge assertions through the existing fake GitHub and real outbox path.
Changing merge policy would alter existing failed-check and draft behavior
without being needed to retry CI. The PostgreSQL tests remain CI-only under
the repository gate declaration; local pytest skips them.


## Issue #457 — finalize findings CI repair

### 2026-11-29 — Seed closed sub-issues before testing finalize dispatch

The PostgreSQL shards failed three new sweep/intake tests because their epics
had no sub-issues. `boardrules.rule_finalize_epic` deliberately ignores cards
whose `subs_total` is zero, so those fixtures never reached the findings guard
or the resumed finalize dispatch. Seed a closed child through the existing
fake GitHub `subs` mapping, as the established finalize test does. In the
resume test the closed child is the retained filed finding, issue 91. Keep
all exact sweep-note, counter-reset, retained-record and job-target assertions.
Rejected: allowing empty epics through the production rule or relaxing the
assertions; neither would prove the story's behavior for completed epics.
The PostgreSQL-backed reproduction remains CI-only under the gate contract.

## Issue #463 — expose failed pre-review hand-offs

### 2026-11-30 — Feature Design: the settled public note classifies the cap

Keep the last failed, no-verdict pre-review's settled note in the existing
workspace- and project-scoped per-head attempt evidence. That note is already
the bounded public text used by the `Autop / pre_review` status; storing it
through the common failure helper applies the same second-line redaction. At
the attempt cap, its presence selects guidance to fix the underlying failure
and then remove `needs-human`, while a sequence of completed reviewer verdicts
has no stored failure and retains the existing push-a-new-commit wording.

Rejected: classifying from runner-specific setup or result codes, which would
miss future pre-review failures and duplicate runner semantics; changing the
runner protocol, because the plane already receives the public note; and
changing the verdict-cap comment, which is existing reviewer workflow outside
this issue.


## Issue #43 — publish bounded policy refusals

### 2026-12-12 — Revalidate timeout notices without unreadable target policy

Only the current revision's canonical `policy_unavailable` refusal may skip
GitHub target-policy reads at publication. It still requires live project and
repository coverage, author write access, and an unchanged source. This path
grants no work capabilities. Rejected: accepting any unavailable guard result,
which could publish after source or access verification failed; and rerunning
all target-policy reads for the notice, which repeats the failure it reports
and leaves the thread silent (FR-003).

Treat `implementation_hold.UNKNOWN` as unavailable in the unified comment
guard, retaining the helper's fail-closed result for its other callers. This
preserves bounded retries for dependency-read failures, including 404 (FR-005),
instead of presenting an unverified hold as a confirmed policy refusal.

### 2026-12-12 — CI repair: distinguish the PR from its worked issue

The new permission-split seam fixture gave PR #12 the head `feat/issue-12`.
The review builder correctly treats that branch as work on issue #12 and
checks its native parent, causing the no-PR-parent-read assertion to fail.
Use issue #7 as the worked issue of PR #12, seed its readable issue view,
and assert that its parent is checked while the PR's parent is never read.
Keep the exact queued-review and head-SHA assertions and the permission
split fake unchanged. Rejected: removing the parent-read assertion or changing
production epic routing, which would lose acceptance coverage or weaken
existing issue-parent constraints. PostgreSQL execution remains CI-only under
the repository gate declaration.

### 2026-12-12 — CI repair: bind the timeout fixture to its PR head

All three PostgreSQL shards failed the PR cases of the bounded-refusal test
before validation: the fixture seeded a pull request at `SHA` but created its
request without that head. Pass the seeded SHA to the existing request helper,
as other PR recovery tests do, so the real coordinator accepts the sequence
and the test reaches the persistent dependency failure. Keep every refusal,
exactly-once publication, terminal-state, and no-work assertion unchanged.
Rejected: relaxing the coordinator's verified-head requirement or assertions;
the failure is incomplete test setup, not a product-policy defect. PostgreSQL
execution remains CI-only under the repository gate declaration.


## Issue #51 — reconcile spec-defect reviewer requests

### 2026-12-14 — Use request events after the head-specific explanation

FR-007 requires one human-review request per head even when GitHub applies
the request but its response is lost before verdict publication. Opt only
spec-defect holds into reconciliation against the PR timeline: require the
ATC-authored explanation for the head and subsequent ATC request events for
every intended user or team. Completed or removed requests still count;
a new head has a separate explanation. Missing or truncated timeline evidence
leaves settlement retryable. Other handoff policies retain their behavior.

Rejected: treating the explanation as completion, which loses requests when
settlement stops before the POST; checking only active requests, which can
notify a human again after they already answered; recording success only
after the POST, which leaves the lost-response window open. This corrects
the plan's assumption that explanation deduplication also deduplicates the
request. No runner, schema, or protocol change is required.

## Issue #109 — Solo runner claims

### 2026-12-30 — Validate the offer before creating the attempt

Check the configured commit identity inside the claim transaction. Jobs bound
to a repository also require its registered git directory. A new offer missing
a required field records a failed job with a reason and no attempt. Saving a
new or changed identity in a Solo project runs the preparation planner to
replace failed clone jobs for repositories still missing from runner inventory.
If the configuration is removed before a claim is replayed, return no job and
keep the original lease fenced because the runner may have received the first
response.

Checking these fields after the lease commits could leave a runner slot occupied
and emit start-of-run actions for work the runner never received.

## Issue #112 — Solo setup

### 2026-12-31 — Keep repeat setup safe for existing runners and repositories

Derive the project slug from its display name and the control repository name
from the Git directory. Read the default branch from symbolic HEAD, including
an empty repository whose HEAD already names a branch. Reuse a registered
repository when its name and directory agree. Refuse a conflicting directory
to avoid redirecting existing jobs.

When setup finds an existing runner name, keep its current enrollment and
credentials. Issuing another enrollment on a repeat run would invalidate a
pending token. A repeated setup can update the identity and any explicitly
supplied review routes while preserving the rest of the project configuration.
