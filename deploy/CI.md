# Main-branch production deployment (D90)

Deployment-specific values use the placeholder vocabulary documented at the
top of [RUNBOOK.md](RUNBOOK.md); `<deploy-service-account>`, `<zone>`, and
`<iap-firewall-rule>` name the CI identity, VM zone, and IAP firewall rule.

Pushes and manual dispatches of `.github/workflows/ci.yml` on `autop-dev/atc`
main deploy the existing `<vm-name>` VM in `<project-id>`, `<zone>`.
PRs only test: the Python/PostgreSQL suite and deployment checks run on the PR
into main. A push to main runs only the `deploy ATC` job, without rerunning
those gates (control C80); a manual dispatch runs the gates and the release
side by side. The workflow serializes main runs without cancellation and skips
superseded SHAs. Actions are pinned by SHA; only the deployment job can request OIDC.

The identity is `<deploy-service-account>@<project-id>.iam.gserviceaccount.com`, federated
through pool `atc-github`, provider `github`. The provider requires owner ID
334151979, repository ID 1482264322, main, this workflow on main, and a push or
manual event. There are no service-account keys or GitHub deployment secrets.

## Configuration and secrets (C46)

- **Non-secret configuration** is the repository's GitHub Actions variables
  whose names start with `ATC_` (Settings → Secrets and variables → Actions →
  Variables, or `gh variable set NAME -R autop-dev/atc`): public URLs, App ids,
  slugs and client id, the backup bucket and age recipient, tunables and
  `ATC_SIGNUP_ALLOWLIST`. Variables are visible to repository collaborators;
  never put a secret in one. Before reading any secret, `render_env.py`
  refuses, naming the variables and never a value: a configuration that is
  not a JSON object, a non-`ATC_*` name, a secret name, a release-managed name
  (`ATC_ENV_FILE`, `ATC_KEYS_DIR`, the three key paths, `ATC_DATABASE_URL`,
  `ATC_DB_PASSWORD_URL`, `ATC_TAG`, `ATC_BUILD`), a rehearsal-only port
  (`ATC_HTTP_PORT`, `ATC_HTTPS_PORT`: production publishes 80 and 443), a
  missing required name (`ATC_API_HOST`, `ATC_PUBLIC_URL`, `ATC_WEB_ORIGIN`,
  `ATC_APP_ID`, `ATC_CLIENT_ID`,
  `ATC_CODER_APP_ID`, `ATC_CODER_BOT_USER_ID`, `ATC_REVIEWER_APP_ID`,
  `ATC_BACKUP_BUCKET`,
  `ATC_BACKUP_AGE_RECIPIENT`), and a value that is not a string or holds a
  quote, newline or NUL, or ends with a backslash (a single-quoted Compose
  value cannot). An empty, unreadable or malformed secret, or one holding such
  a character, is refused by id before anything is written.
- **Secrets** are Secret Manager secrets in `<project-id>`, read as
  `latest` by the VM identity `<vm-service-account>`, which holds
  `roles/secretmanager.secretAccessor` on each of them and nothing else:
  `atc-db-password`, `atc-session-secret`, `atc-webhook-secret`,
  `atc-client-secret`, `atc-coder-webhook-secret`,
  `atc-reviewer-webhook-secret`, `atc-private-key`, `atc-coder-private-key`,
  `atc-reviewer-private-key`. The deploy identity cannot read them.
- **Applying a change**: edit the variable or add a secret version, then run
  the workflow on main (`gh workflow run ci.yml -R autop-dev/atc --ref main`).
  The VM files are rendered on every release; a manual edit there is lost at
  the next deploy. GitHub variables cannot be empty, so "allowlist set but
  empty" is expressed by listing only the operator's login.

Permissions: OS Admin Login on `<vm-name>` only; a custom project discovery role
(`compute.projects.get`, `compute.instances.list`, `resourcemanager.projects.get`);
Service Account User on the existing VM identity `<vm-service-account>`; and IAP tunnel access
on this VM, port 22 only. Firewall `<iap-firewall-rule>` permits TCP 22 from
Google IAP's `35.235.240.0/20` to tag `<vm-tag>`. It does not expose public SSH.
The ephemeral OS Login SSH key expires after one hour; each signed certificate
expires after five minutes. OS Admin Login necessarily allows root execution on
this VM; protect main accordingly. No Compute Instance
Admin or project Editor role is granted. In particular, the identity does not
have `compute.instances.getGuestAttributes`: after the upload creates the key
and records the host key, `deploy/vm-ssh.sh` opens the IAP tunnel separately and
uses OpenSSH with that known host instead of asking gcloud to re-read it.

The local control package keeps the one-time setup in `deploy/configure-ci.py`.
That script also configures web's separate OIDC identity, with Firebase Hosting
Admin and main-only workflow restrictions. Hosting IAM is project-scoped; web's
workflow explicitly deploys only `hosting:app` (`autop-console`).

## Release and recovery

1. Upload `git archive` of the checked-out SHA, `release.sh` and
   `atc-config.json` (the repository's `ATC_*` Actions variables) through IAP.
   No secret, App key, or authenticated Git remote reaches Actions or the archive.
   This creates the one-hour OS Login key and pins the VM host key. Subsequent
   commands use `deploy/vm-ssh.sh`, which discovers the OS Login username,
   instance id, and service account through already-authorized reads, signs a
   fresh five-minute certificate for that instance, opens an IAP tunnel, and
   keeps strict host-key verification enabled.
2. Run the script under a transient systemd unit with a 30-minute limit; it
   survives an SSH disconnect. `deploy/vm-release.sh` retries only an exact
   pre-session public-key refusal: exit 255, empty stdout, and OpenSSH's
   local-only verbose log showing exhausted authentication without an
   authenticated-session marker. Remote output cannot forge that evidence.
   Every ambiguous failure remains single-shot. Acquire `/srv/atc/deploy.lock`
   and extract to a unique `/srv/atc/releases/<SHA>-<run>-<attempt>` directory.
3. Render `/srv/atc/shared/.env` and `shared/keys/*.pem` (`render_env.py`, C46):
   secrets from Secret Manager read by the VM's own identity, configuration
   from `atc-config.json`. Everything is fetched and validated before anything
   is written.
4. Validate Compose, build both images tagged with the full SHA and load the
   plane's settings in the new image while the previous API keeps serving. A
   missing secret or malformed variable fails here, with no outage. Leave
   PostgreSQL and its volume in place.
5. Stop ATC (45-second grace for long polls), take an encrypted backup with the
   previous backup image, and run the transactional migrations once.
6. Start ATC/backup and await health, recreate Caddy for the new bind-mounted
   config, and verify public HTTPS readiness. Only then update `current` and
   `/srv/atc/deployed-sha`. CI checks the running image tag and health as well.

There is a short API outage during backup/migration/startup. Runners reconnect;
GitHub deliveries can be redelivered. Build failures leave the API running.
Backup or transactional migration failures restart the previous container.
After a successful migration, failures require investigation/manual recovery:
CI never restores data or starts an older image against a newer schema.

Inspect a detached release with `sudo systemctl status atc-deploy-<release>`
and `sudo journalctl -u atc-deploy-<release>`. Do not launch competing manual
Compose updates; use the same VM lock. Releases/images are retained for recovery;
monitor the 30-GB disk and prune reviewed obsolete releases/images manually.
Do not prune database, backup or Caddy volumes. If CI reports an ambiguous SSH
failure, inspect the unit and `deployed-sha` before rerunning.

OS Login can refuse the ephemeral key (`Permission denied (publickey)`) moments
after an earlier step used it. The read-only steps (release journal, final
verification) therefore go through `deploy/vm-read.sh`, which retries up to four
attempts with 10/20/40-second backoff and prints only the successful attempt's
output. The release retries only that exact pre-session refusal through
`deploy/vm-release.sh`; it never retries an ambiguous disconnect or any failure
after OpenSSH records that a session authenticated. The upload remains
single-shot.

Validation: `tests/test_release_script.py` mocks external commands and exercises
ordering, backup/migration failures, and failures after schema changes;
`tests/test_vm_ssh_script.py` covers the least-privilege certificate-based
IAP/SSH transport, `tests/test_vm_release_script.py` covers the narrow
pre-session retry boundary, and `tests/test_vm_read_script.py` covers the
read-only retry with a fake transport.
Run the full repository gates and `deploy/rehearse.sh` when changing deployment
code.
