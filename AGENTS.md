# AGENTS.md — atc

In-repo discipline for the ATC control plane. Cross-repo rules, architecture
invariants, and the design record live in the workspace root `AGENTS.md` and
`specs/001-atc-platform/` on the operator's own machine.

**In an Autop job those files are not on the runner, by design.** Do not look
for them: never run `find ..`, `find ~` or any search outside this checkout
for another `AGENTS.md`, the workspace root or the design record (such a
search over the runner's worktrees stalls the job, runner#203, runner#210).
This file, the issue and the pinned spec staged with the job are everything
the work needs. When one of them seems to be missing, say so in the PR and
carry on.

## What this repo is

The multi-tenant control plane served at `api.autop.dev`: GitHub App intake,
GitHub sign-in, tenants → workspaces → projects → repos, PostgreSQL state,
scheduler and the deterministic flows ported from the Autopilot core, the
runner lease API, and the REST API the console consumes. It never clones a
repository, never runs a model, and never holds a provider credential or a
personal access token — `atc/settings.py` refuses to start if one is present.

## Layout

```
atc/settings.py   env + credential boundary; the three Apps' settings
atc/app.py        app factory, error mapping, /healthz vs /readyz; lifespan loops:
                  lease sweeper (5 s), plane actions (10 s), scheduler (15 s)
atc/services.py   long-lived collaborators (db pool, GitHub client, Apps)
atc/serve.py      production entrypoint: uvicorn + JSON logging, no access log (D25)
atc/logconfig.py  JSON log lines, scrubbed of token shapes and query strings
atc/tenancy.py    org ownership checks and linking (D23)
atc/protocol.py   runner protocol range (mirror of runner/autop_runner/protocol.py)
                  and per-feature minimum versions (`packet.min_protocol`)
atc/redact.py     second-line redaction of runner-supplied text
atc/projectconfig/  project config = projects.json v2 plane keys (D43): schema
                  (translator), resolve (the core's route resolver), policy
                  (automerge, review, mentions, scheduler)
atc/routing.py    FlowRoute for packets; open circuits injected at claim
atc/actions.py    execute the plane-actions outbox as Autop ATC (D44)
atc/orphans.py    the one-per-project orphan human task (+ dependency, comment)
atc/incident_task.py  one marker-backed human task per credential incident,
                  in the control repo (core 5885ecf)
atc/scheduler.py  timers: reconcile, one due sweep per tick (+ ownership, D23),
                  retros, retention
atc/verdicts.py   revalidate a runner verdict and post it once as Autop Reviewer (D36)
atc/runner_releases.py  the latest published runner version: the hourly
                  bounded index poll, cached in `plane_facts` (spec 028 US3)
atc/db/           pool + fail-closed transactions; migrate.py runner
db/migrations/    NNNN_name.sql, applied in order, checksummed
atc/store/        identity · intake (platform scope, D20) · WorkspaceStore · JobStore
                  · runners · leases (protocol + claim/settle hooks) · verdicts
                  · circuits (provider cooldowns) · actions (outbox) · counters
                  (attempts.json keys) · review_health (review-runtime window and
                  incident, core 3ad2da6) · incidents (credential incidents per
                  project/org, rows in `escalations`; an open
                  `credential-invalid` one holds the project's sweeps and
                  retros, core 5885ecf) · retention · timing (pure attempt and
                  job timing of the job detail: queue wait, execution seconds,
                  lease-capped live time; control spec 004) · service_info
                  (the runner's per-attempt service-information snapshot:
                  allowlist validation, stripped from stored events, kept on
                  `attempts.service_info`; protocol 8, control spec 004;
                  `job_spend`, the job detail's `spend` from stored
                  snapshots only) · pr_snapshots (the console's read of the
                  merge pass's per-PR decision and reasons; control spec 037)
                  · runner_auth (a runner's per-runtime
                  login state from register, protocol 18: one escalation per
                  runner and runtime, opened on `failed`, resolved on `ok`;
                  spec 029)
atc/github/       client, App JWT/tokens, webhook signatures, tenancy reads,
                  pulls, threads, issues (plane writes), board (org Projects v2),
                  boardview (the console's bounded read-only board query),
                  reads (check rollup, parents, write access, reviewer feedback),
                  contents (the audit report's one Contents write, as Autop
                  Coder; control spec 035 US6)
atc/auth/         OAuth sign-in, sessions, CSRF/Origin
atc/api/          /api/v1 (console; v1_runners: runners, jobs, escalations;
                  v1_console: job events page + SSE stream resumable by
                  `<attempt>:<sequence>` cursor, re-run, read-only board;
                  v1: `GET …/projects/{project_id}/pulls`, each PR's last
                  merge decision and hold reasons, newest 100),
                  /api/runner/v1, /webhooks/github/{app}, request guards
atc/flows/        job builders (implement, review, pr_jobs, epic, retro, followups
                  = the one gated creation path) · outcomes / outcomes_implement /
                  outcomes_pr (claim + terminal settle, D44) · gates (attempt caps) ·
                  review_retry · review_completion (handled-trigger record,
                  start-failure refund, completion hand-off reply; core
                  2b3bc73/66ffb7a) · intake / intake_pr / intake_review (webhooks → jobs) ·
                  intake_push (Autop Coder heads into the ownership ledger, C32) ·
                  boardrules / boardsnap / sweep (the deterministic board sweep)
                  · suppression (unchanged-implement fingerprint, core ca2c722)
                  · coverage_sync (the sweep's GitHub re-read of an org's
                  installation repos before the control-coverage rule,
                  spec 032 US2)
                  · timeout_handoff (the timeout-draft hand-off record: the
                  Blocked retry and the pre-review hold, core eef7e7b)
                  · credentials (credential_invalid / auth-proof causes, core
                  f597b8d, fb0ed26)
                  · credential_recovery (the no-agent exact-SHA recovery of a
                  kept checkout: pending record, runner-bound protocol-4 job,
                  hand-off; core 5885ecf, D78)
                  · issue_mention (a trusted `@autop-coder` on a plain
                  issue: intake gates, re-reading builder, protocol-4 job,
                  settle without issue label/card writes; core f10f526, D86)
                  · reap (the worktree reaper's plane half: due
                  `reap_worktrees` jobs per runner and repo from the sweep,
                  PR map in the packet, busy branches at claim, report on
                  settle; protocol 5, spec 306 / D94)
                  · deploy_gate (a final epic PR opened past open
                  `human-task` blockers: pending `Autop / deploy-blockers`
                  status, one marked comment, the record automerge waits on;
                  spec 300 / D94)
                  · epic_release / release_set / release_order (a
                  multi-repository epic released as a coordinated set:
                  members from branch evidence vs `Integration
                  repositories:`, one finalize per repo (protocol 11), the
                  sibling status table, `Release order:` merge holds, close
                  after every release; control spec 012)
                  · review_abort (one marked explanation per head and reason
                  of a no-verdict pr_review, core d209ab4)
                  · review_partial (a turn-capped reviewer's output as
                  non-verdict PR evidence, core 99ef7f8) · review_runtime
                  (startup faults per project/runtime: incident, pending
                  jobs, requeue on recovery, core 3ad2da6)
                  · implementation_hold / implement_holds (live holds on a
                  worked issue: labels, native blockers, `Blocked-by:` body
                  refs; the read before settle and in pre-review, and the
                  outbox guard that fails an implement's publication group,
                  control C9 and spec 005 US2)
                  · pending_queue (the console's queue view in start order
                  with "waiting on" reasons, core c81652d)
                  · reconcile (D4) · mergepolicy / targetmerge (automerge;
                  orphaned `Autop / ci-fix` and `Autop / revise` statuses are
                  finalised by the merge pass through the outbox, spec 037) ·
                  rubric, mention_context, suggestions (copied from the core)
                  · authoring (a person message as one `authoring_turn`:
                  packet, runner pin, settle into a message, proposal or
                  failure, the live-turn view; spec 042 US3)
                  · authoring_validate (a proposal against S4.1 and the
                  turn-result contract, by item and rule) · authoring_filing
                  (confirm plans the filing as outbox actions in S4.2 order,
                  discard reopens; no GitHub write; spec 042 US4)
                  · human_followup_context (an epic's post-release source
                  bundle: epic, pinned spec.md, exact release PRs and their
                  comments, bounded and redacted, or a refusal; spec 023)
                  · human_followup_jobs (the one versioned
                  `epic_human_followups` analysis per release set: frozen
                  bundle, tool-free route, protocol 17, the closed-epic
                  waiting record; spec 023 US2)
                  · human_followup_results (that analysis' settle: the whole
                  report re-validated against the frozen bundle and project
                  repos, one `file_epic_human_followup` per stable identity,
                  `[]` recorded complete, one nonblocking epic comment on
                  failure; spec 023 US4)
deploy/           compose.yml (prod/dev profiles), Caddyfile, render_env.py
                  (VM env + keys from GitHub variables and Secret Manager,
                  C46), backup/ (image, backup.sh, restore.sh), rehearse.sh
                  (local prod rehearsal with throwaway secrets), README.md,
                  RUNBOOK.md (operator steps)
tests/            pytest; conftest scrubs env; fakegithub.py (+ fake_plane.py);
                  harness.py; world.py (tenant + project + runner for flow tests)
                  runnerworld.py (runner-protocol tenants and helpers; `conftest`
                  builds the `runner_world` fixture from it)
```

Files stay under ~800 lines with one responsibility. When porting from the
core, name the source module in the commit body.

## Gates

```sh
python3.13 -m venv .venv && .venv/bin/pip install -q -r requirements.txt -r requirements-dev.txt
.venv/bin/pytest -q
.venv/bin/ruff format --check .
.venv/bin/ruff check .
cp -n deploy/.env.example deploy/.env; docker compose -f deploy/compose.yml --env-file deploy/.env --profile prod config -q
shellcheck -S warning deploy/*.sh deploy/backup/*.sh scripts/*.sh
deploy/rehearse.sh   # when deploy/ code or the Dockerfile changes (Docker; ~1 min)
```

`.github/autop-gates.toml` declares which of these an Autop job runs (control
spec 059). `ruff` and `pytest` are local everywhere. The PostgreSQL-backed
suite with coverage, the Compose and Caddyfile config, `shellcheck` and the
image builds are CI-authoritative (`coverage` and `deployment-checks` jobs):
run them locally when the tool or database is available. A job that can't run
one lists it under `Gates not run locally` in the PR body instead of
installing tools or stopping. The plane holds a release into `main` until those
checks pass. PRs into `epic/*` run no CI (C56) and are not held on them.

The rehearsal is a human check, not a stop: docs under `deploy/` (`*.md`)
never need it, and CI does not run it. A job without a working Docker engine
(a runner container) does not stop for it. It lists the rehearsal under
`Pending human verification` in the PR body, with the command.

Store and API tests use `ATC_TEST_DATABASE_URL` (a *disposable* database: the
suite drops and rebuilds its schema); without it they skip locally and run in
CI against a PostgreSQL container started behind the Docker Hub mirror
(`scripts/ci_docker_mirror.sh`, #109). `pytest.ini` runs the suite on up to four
pytest-xdist workers, each migrating its own `<dbname>_gwN` database on the
same server (about 1.5 min instead of 9); `-n 0` runs serially against the
configured database. Inside an Autop job every name also carries a hash of the job
directory and the job drops its databases at session end, so concurrent jobs
sharing a runner's test server (the runner `test_postgres` setting, C99)
never touch each other's. An older `.venv` without pytest-xdist rejects `-n`:
reinstall `requirements-dev.txt`. Locally:

```sh
docker run -d --rm --name atc-test-pg -e POSTGRES_USER=atc -e POSTGRES_PASSWORD=atc \
  -e POSTGRES_DB=atc_test -p 127.0.0.1:5434:5432 postgres:17 -c max_connections=200
ATC_TEST_DATABASE_URL=postgresql://atc:atc@127.0.0.1:5434/atc_test .venv/bin/pytest -q
```

Coverage is measured in CI only, on three `tests` shard jobs: each runs a
third of the collection (`tests/sharding.py`, selected by the
`PYTEST_ATC_SHARD*` hook in `tests/conftest.py`) on two xdist workers against
its own database. The `coverage` job combines their data, prints the full
`term-missing` report, runs `scripts/coverage_gate.py` against
`coverage-baseline.json` and `coverage-floors.json`, and uploads `coverage.json`
as the `coverage-atc` artifact. The local command is unchanged and never shards.

Console work against a local plane: `scripts/dev_session.py` seeds a
signed-in tenant, a linked org with covered repos and a project into a
loopback-only disposable database and prints the session cookie (OAuth cannot
complete locally); `web/tests/e2e-local.spec.ts` drives the console, a real
`autop` runner and a noop job through it.

Tests never reach github.com: the app takes an injected httpx transport
(`tests/fakegithub.py`) and in-memory App keys.

## Code review focus

- Any store or API path that is not workspace-scoped, or a project path that
  accepts a repo or board outside the project's organisation.
- A secret in a response, event, log line, or exception message
  (`Settings.__repr__` is the pattern: names, never values).
- Webhook handling before signature verification or without delivery dedup.
- A GitHub mutation without a current-epoch check; a retry of mutating work
  without reconciliation; a lease/lock transition outside its transaction.
- A mutating route without session + CSRF header + trusted Origin.
- A wire-message change under `/api/runner/v1` without a protocol range bump
  mirrored in `runner`.
- Readiness that can answer 200 while the schema revision is stale.

## Workspace console authorization

Workspace ownership remains `workspaces.tenant_id`; Viewer and project-member
grants never enter ownership, linking, webhook, or scheduler enumeration.
Console discovery uses `WorkspaceAccessStore` and reports requester-relative
`owner|member|viewer` roles and defaults. `workspace_scope` resolves access from
PostgreSQL on every request: foreign or revoked access is 404. A known Viewer is
limited to the exact GET route-template allowlist, while a member is limited to
`MEMBER_ROUTES`, then bound to the granted project ids and those projects'
organisation ids; every other route is 403 before its handler and every foreign
project or organisation is 404. Member list reads are filtered by the same
project set, and job event streams re-check the job's project membership before
every event and idle poll. Organisation ownership refreshes always use the
workspace owner's login, never the member's. Authentication, CSRF/Origin,
nested workspace scoping, redaction, and own-account logout/deletion still apply.

## Conventions

Trunk-based on `main` while pre-alpha. Conventional Commits, imperative subject
≤ 70 chars, body says why, AI co-author trailer. `ATC_` prefix for every
environment variable. No secrets in the repo, ever — `deploy/.env` and
`deploy/keys/` are gitignored.

## Automatic deployment (D90)

A push to main deploys to the existing `atc-api` VM through repository-,
workflow-, and main-restricted OIDC, IAP, and OS Login. PRs run the gates and
never deploy; the push runs only the release job, not the gates again (C80).
`deploy/release.sh` serializes on the VM, builds before downtime, stops the
old scheduler, backs up, migrates, starts the new release, and verifies
readiness. Never bypass CI gates, copy production secrets into Actions, or
automatically roll back a successfully migrated database. Production
configuration is the repository's `ATC_*` Actions variables and secrets are
Secret Manager, read on the VM by `deploy/render_env.py` (C46). See
`deploy/CI.md` for identity scope, recovery, and operational limits.
