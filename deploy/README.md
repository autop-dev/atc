# Deploying `api.autop.dev`

Target at alpha (decision D-D): one Google Compute Engine VM (planned as
`e2-micro`, resized to `e2-small` and running as one) in
`us-central1` (Always Free tier), Debian 12, Docker Engine + Compose plugin.
Main CI automatically updates the existing VM after all gates pass (D90;
[`CI.md`](CI.md)). Provisioning, DNS, bucket and GitHub App changes remain
operator actions; see [`RUNBOOK.md`](RUNBOOK.md).

## What runs

| Service | Image | Role | Memory limit |
|---|---|---|---|
| `caddy` | `caddy:2`, pinned by digest in `compose.yml` | TLS (ACME), HSTS, body limits (25 MiB `/webhooks/*`, 4 MB elsewhere), readiness-gated proxy, JSON access log without query strings (D25) | 128 MB |
| `atc` | `autop/atc:$ATC_TAG` (this repo's Dockerfile, built on the VM) | `python -m atc.serve`: uvicorn, one worker, JSON logs, no access log; read-only root FS, no capabilities | 640 MB, no swap |
| `migrate` | same image | one-shot `python -m atc.db.migrate`; `atc` starts only after it exits 0 | 192 MB |
| `postgres` | `postgres:17`, pinned by digest in `compose.yml` | `scram-sha-256`, `shared_buffers=128MB`, 40 connections; **never published** | 512 MB |
| `backup` | `autop/atc-backup:$ATC_TAG` (`deploy/backup/`) | daily `pg_dump \| age -r <recipient>` → Cloud Storage at `ATC_BACKUP_AT` UTC | 160 MB |

Limits are ceilings, not reservations. Measured resident use in the local
rehearsal (idle, after checks): atc ≈ 59 MB, postgres ≈ 84 MB, caddy ≈ 16 MB,
backup ≈ 1 MB; in production after a day, atc ≈ 520 MB and postgres at its
old 320 MB limit. The limits are sized for the e2-small's 2 GB with Docker
and Debian. `atc` has no swap allowance (`memswap_limit` equals `mem_limit`):
with Docker's default it thrashed inside its own cgroup while the host had
free RAM, stalling every request (2026-12-04); at its limit it is now killed
and restarted instead. `atc-diag mem` (RUNBOOK.md) shows RAM, swap and major
page faults per service. **Upgrade trigger**: a service near its limit or
swapping in `atc-diag mem` → raise limits with the VM (`e2-medium`: stop,
change machine type, start, then the limits here).
`release.sh` never recreates PostgreSQL, so a new `postgres` limit or setting
applies only after `docker compose … --profile prod up -d --no-deps postgres`
by the operator (a short outage).
Workers and pool grow together: `ATC_WEB_CONCURRENCY` × `ATC_DB_POOL_SIZE`
(default 10) must stay under PostgreSQL's 40 connections minus 2 (migrate,
backup); long-poll claims hold a pooled connection only while they query.

Logs: every service logs to stdout; the Docker `json-file` driver rotates at
10 MB × 5 files per container. `docker compose logs -f atc` shows one JSON
object per line (`ts`, `level`, `logger`, `msg`, `exc`), already scrubbed of
token shapes and query strings (`atc/logconfig.py`).

Health: `/healthz` = process up; `/readyz` = PostgreSQL reachable and the
applied migrations exactly this release's. Caddy polls `/readyz` every 10 s
and routes nothing while it fails (clients get 503; GitHub redelivers).

## Local rehearsal (safe, repeatable)

```sh
deploy/rehearse.sh            # ~1 minute; KEEP=1 leaves the stack up
```

Builds both images, starts the prod profile as Compose project
`atc-rehearsal` on ports 18080/18443 with **throwaway** secrets, RSA keys and
age keypair (never `deploy/.env` or `deploy/keys/`), and checks: migrate
before atc, HTTPS `/readyz`, security headers, a signed webhook accepted, its
replay deduplicated, a bad signature refused, a 10 MB webhook admitted and a
10 MB body elsewhere refused by Caddy, no OAuth code/state/secret in any log
line, JSON-only atc logs, Caddy's readiness gating across a database outage,
an encrypted backup, a restore that refuses the live database and restores a
scratch database with identical row counts. Results of the phase-6 run are
recorded in `specs/001-atc-platform/DECISIONS.md` (Phase 6 — prepared).

## Updating

Merge a PR into `main`; the PR ran the Python/PostgreSQL and deployment checks
in `.github/workflows/ci.yml`, and the push to main runs only its production
job (control C80). A main-only manual workflow dispatch retries the deployment
(and reruns the gates alongside it). The job uploads a `git archive` of the tested SHA (no GitHub
credential on the VM) and invokes `deploy/release.sh`. See [CI.md](CI.md).

The previous release remains available for operator recovery. Roll back only
if the database schema is unchanged: old code refuses newer schemas. Across
a migration, use the encrypted backup and RUNBOOK.md §Recovery; CI never
restores a database automatically.

Direct calls to the VM transport scripts read their target from the environment:
`ATC_VM_NAME` is the Compute Engine instance name, `CLOUDSDK_CORE_PROJECT` is
its GCP project id, and `CLOUDSDK_COMPUTE_ZONE` is its zone. All three are
required for direct calls; the scripts fail before making a cloud request when
one is missing. The byte-identical production workflow's `deploy` job instead
recovers the VM name from the OS Login certificate created by its upload step.

## Backup and restore

`backup.sh once|schedule|restore` (`deploy/backup/`). The dump is encrypted
to the operator's age **public** key inside the container; the VM never holds
plaintext or the private key. Upload is pluggable (`ATC_BACKUP_UPLOAD`):
`gcs` (JSON API with the VM service account's metadata token; object-create
only, `ifGenerationMatch=0` so nothing is ever overwritten), `dir` (rehearsal),
`none`. Local copies are pruned after `ATC_BACKUP_KEEP_LOCAL_DAYS` (3).

```sh
# one-off backup now
docker compose -f deploy/compose.yml --env-file deploy/.env --profile prod run --rm backup once
# restore drill into a scratch database (identity mounted read-only, only for the drill)
docker compose -f deploy/compose.yml --env-file deploy/.env --profile prod run --rm \
  -v /path/to/operator-age.key:/run/age/identity:ro -v "$PWD/restore:/restore:ro" \
  backup restore /restore/atc-<stamp>.dump.age atc_restore
```

Targets: 24 h RPO (daily), 4 h RTO. Rehearsal timings are in DECISIONS.md.

## Local development

```sh
docker compose -f deploy/compose.yml --env-file deploy/.env --profile dev up -d postgres-dev   # 127.0.0.1:5433
ATC_DATABASE_URL=postgresql://atc:<ATC_DB_PASSWORD>@127.0.0.1:5433/atc .venv/bin/uvicorn atc.app:app --port 8000
```

Never point a public tunnel at a local plane; webhooks are replayed from
fixtures in tests.

## Validation

```sh
docker compose -f deploy/compose.yml --env-file deploy/.env --profile prod config -q
docker run --rm -e ATC_API_HOST=api.autop.dev -e ATC_WEB_ORIGIN=https://app.autop.dev \
  -v "$PWD/deploy/Caddyfile:/etc/caddy/Caddyfile:ro" \
  caddy:2 caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
shellcheck -S warning deploy/*.sh deploy/backup/*.sh
```

Never run `docker compose … config` **without** `-q` against the real
`deploy/.env`: it prints resolved environment values.
