# Alpha runbook — `api.autop.dev`, `app.autop.dev`, runner, acceptance

Placeholders name operator-owned deployment values: `<project-id>` and
`<project-number>` are the GCP project identifiers; `<backup-bucket>` is the
Cloud Storage bucket; `<vm-name>`, `<network-name>`, and `<vm-tag>` are the
Compute Engine resources; `<vm-service-account>` and
`<diagnostic-service-account>` are IAM account names; `<operator-login>` and
`<operator-host>` identify the operator; `<approved-login>` is another admitted
user; `<runner-name>` is the registered runner; `<board-node-id>` is its GitHub
Projects node id; and `<other-project-id>` is any unrelated local gcloud
default.

The ordered operator procedure for phase 6 (`specs/001-atc-platform/plan.md`).
Everything marked **RESTRICTED** changes production, cloud, DNS, GitHub App
or secret state and is run **by the operator only** (workspace `AGENTS.md` →
Restricted). Agents prepared and rehearsed everything else; nothing below has
been executed. Each step has a **Check** (what you must see before going on)
and a **Rollback**.

Secrets are referenced by variable name or file path only. Never paste a
value into a terminal that logs, a ticket, or a chat. Never run
`docker compose … config` without `-q` against a real `.env` (it prints
values).

Design record: `specs/001-atc-platform/` (`DECISIONS.md` → *Phase 6 —
prepared* holds the local rehearsal results this runbook relies on).

---

## 0. Before you start (local, not restricted)

State found on 2026-09-27 (read-only queries): the GCP project
`<project-id>` has **billing disabled** and the Compute Engine API **not
enabled**; your `gcloud` default project is `<other-project-id>`, so **every
command below passes `--project` explicitly**. DNS for `autop.dev` is on
Cloudflare (apex → Firebase `199.36.158.100`), no `api`/`app` records, no CAA
records (nothing to add for Let's Encrypt or Google's CA). Firebase has one
Hosting site, `<project-id>` (the landing page).

Shell variables used throughout (operator machine):

```sh
export ATC_CHECKOUT=/absolute/path/to/atc   # local atc checkout; web is ../web
export PROJECT=<project-id> REGION=us-central1 ZONE=us-central1-a
export VM=<vm-name> NET=<network-name> VM_TAG=<vm-tag> SA=<vm-service-account>
export SA_EMAIL=$SA@$PROJECT.iam.gserviceaccount.com
export BUCKET=<backup-bucket>   # globally unique; write it down
export OPERATOR_IP=$(curl -fsS https://api.ipify.org)/32
```

Pre-flight (all green before step 1):

```sh
cd "$ATC_CHECKOUT" && git status --short && git log --oneline -1     # clean, pushed
gh run list --limit 1                                                  # CI success
deploy/rehearse.sh                                                     # REHEARSAL PASSED
cd "$ATC_CHECKOUT/../web" && npm ci && npm run test:hosting           # 31 passed
```

---

## 1. Billing and APIs — RESTRICTED (payments)

The Always Free `e2-micro` still requires a billing account on the project.

```sh
gcloud billing accounts list                                   # pick the account id
gcloud billing projects link $PROJECT --billing-account=<ACCOUNT_ID>
gcloud services enable compute.googleapis.com iam.googleapis.com storage.googleapis.com --project $PROJECT
```

Set a budget alert (Console → Billing → Budgets & alerts: $5/month, alerts at
50/90/100 %) so a free-tier miss is noticed within days. Re-check the list
prices noted in D-D (e2-micro free tier, external IPv4, egress) now.

- **Check**: `gcloud billing projects describe $PROJECT --format='value(billingEnabled)'` → `True`;
  `gcloud services list --enabled --project $PROJECT | grep compute` → present.
- **Rollback**: `gcloud billing projects unlink $PROJECT` (after deleting the VM, §5).

## 2. Network, firewall, static address — RESTRICTED

A dedicated VPC, so the default network's `default-allow-ssh` (22 from
anywhere) can never apply to this VM.

```sh
gcloud compute networks create $NET --subnet-mode=custom --project $PROJECT
gcloud compute networks subnets create $NET-$REGION --network=$NET --region=$REGION \
  --range=10.20.0.0/24 --project $PROJECT
gcloud compute firewall-rules create $NET-allow-web --network=$NET --direction=INGRESS \
  --allow=tcp:80,tcp:443,udp:443 --source-ranges=0.0.0.0/0 --target-tags=$VM_TAG --project $PROJECT
gcloud compute firewall-rules create $NET-allow-ssh-operator --network=$NET --direction=INGRESS \
  --allow=tcp:22 --source-ranges=$OPERATOR_IP --target-tags=$VM_TAG --project $PROJECT
gcloud compute addresses create $VM-ip --region=$REGION --project $PROJECT
export API_IP=$(gcloud compute addresses describe $VM-ip --region=$REGION --project $PROJECT --format='value(address)')
```

When your IP changes: `gcloud compute firewall-rules update $NET-allow-ssh-operator --source-ranges=<new>/32 --project $PROJECT`.
(Alternative without a home-IP rule: allow `35.235.240.0/20` on 22 and use
`gcloud compute ssh --tunnel-through-iap`.)

- **Check**: `gcloud compute firewall-rules list --filter="network=$NET" --project $PROJECT`
  shows exactly the two rules; `echo $API_IP` prints an address.
- **Rollback**: `gcloud compute firewall-rules delete …`, `gcloud compute addresses delete $VM-ip --region=$REGION`,
  `gcloud compute networks subnets delete …`, `gcloud compute networks delete $NET`.

## 3. Service account and backup bucket — RESTRICTED

The VM's identity can **create objects in one bucket** and nothing else: no
project roles, no read, no delete, no overwrite.

```sh
gcloud iam service-accounts create $SA --display-name="Autop ATC VM (backup writer)" --project $PROJECT
gcloud storage buckets create gs://$BUCKET --project=$PROJECT --location=$REGION \
  --default-storage-class=STANDARD --uniform-bucket-level-access --public-access-prevention
cat > /tmp/atc-lifecycle.json <<'EOF'
{"rule": [{"action": {"type": "Delete"}, "condition": {"age": 35}}]}
EOF
gcloud storage buckets update gs://$BUCKET --lifecycle-file=/tmp/atc-lifecycle.json
gcloud storage buckets update gs://$BUCKET --retention-period=7d     # not locked; protects recent dumps from deletion
gcloud storage buckets add-iam-policy-binding gs://$BUCKET \
  --member=serviceAccount:$SA_EMAIL --role=roles/storage.objectCreator
```

Sizing: a dump of the alpha database is a few MB; 35 dailies stay far inside
the 5 GB-month Always Free allowance (US regions only — keep `us-central1`).

- **Check**: `gcloud storage buckets describe gs://$BUCKET --format='value(location,retention_policy,lifecycle_config)'`;
  `gcloud storage buckets get-iam-policy gs://$BUCKET` lists the SA with `objectCreator` only;
  `gcloud projects get-iam-policy $PROJECT --flatten=bindings --filter="bindings.members:$SA_EMAIL"` → empty.
- **Rollback**: remove the binding; delete the bucket only when it holds no backup you need.

## 4. Backup encryption key — operator secret (not on any server)

```sh
brew install age
mkdir -p ~/.config/autop && age-keygen -o ~/.config/autop/atc-backup.agekey && chmod 600 ~/.config/autop/atc-backup.agekey
export AGE_RECIPIENT=$(age-keygen -y ~/.config/autop/atc-backup.agekey)   # public: goes into the VM's .env
```

Store a second copy of the **private** key offline (password manager). Losing
it makes every backup unreadable; it never goes to the VM or the bucket.

- **Check**: `echo $AGE_RECIPIENT` starts with `age1`.
- **Rollback**: none needed; a new key only affects future dumps.

## 5. The VM — RESTRICTED

```sh
gcloud compute instances create $VM --project $PROJECT --zone=$ZONE \
  --machine-type=e2-micro \
  --image-family=debian-12 --image-project=debian-cloud \
  --boot-disk-size=30GB --boot-disk-type=pd-standard \
  --network=$NET --subnet=$NET-$REGION --address=$API_IP --tags=$VM_TAG \
  --service-account=$SA_EMAIL --scopes=cloud-platform \
  --metadata=enable-oslogin=TRUE \
  --shielded-secure-boot --shielded-vtpm --shielded-integrity-monitoring
```

`--scopes=cloud-platform` is required for the metadata token to reach Cloud
Storage at all; IAM (§3) is what restricts it to object-create on one bucket.
OS Login: your Google account needs `roles/compute.osAdminLogin` (project
owners have it).

- **Check**: `gcloud compute ssh $VM --zone=$ZONE --project $PROJECT -- 'uname -a; free -m'`
  works and shows ~1 GB RAM; `gcloud compute instances describe $VM --zone=$ZONE --project $PROJECT --format='value(machineType,status)'` → `…/e2-micro RUNNING`.
- **Rollback**: `gcloud compute instances delete $VM --zone=$ZONE --project $PROJECT` (the static IP stays reserved).

## 6. VM base system — RESTRICTED

On the VM (`gcloud compute ssh $VM --zone=$ZONE --project $PROJECT`):

```sh
# swap: safety net for the 1 GB micro (deploy/README.md memory budget)
sudo fallocate -l 1G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
echo 'vm.swappiness=10' | sudo tee /etc/sysctl.d/90-swappiness.conf && sudo sysctl --system >/dev/null

# unattended security updates
sudo apt-get update && sudo apt-get install -y unattended-upgrades apt-listchanges
sudo dpkg-reconfigure -f noninteractive unattended-upgrades

# Docker Engine + Compose plugin (Docker's Debian repository)
sudo apt-get install -y ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
sudo apt-get update && sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"      # log out and back in afterwards

sudo mkdir -p /srv/atc/releases /srv/atc/shared/keys && sudo chown -R "$USER" /srv/atc
```

- **Check**: `swapon --show` → `/swapfile 1G`; `cat /etc/apt/apt.conf.d/20auto-upgrades` has both lines `"1"`;
  `docker version && docker compose version` (after re-login, without sudo).
- **Rollback**: remove packages / swap line; or recreate the VM (§5) — nothing stateful yet.

## 7. Code and secrets onto the VM — RESTRICTED (secrets on servers)

> Since C46 these two steps only bootstrap a VM that has never released. Once
> CI deploys it, `shared/.env` and `shared/keys/` are rendered on every
> release from GitHub variables and Secret Manager; see
> [Configuration and secrets](#configuration-and-secrets-c46--restricted-secrets-iam).

No GitHub credential on the VM: the release is a `git archive` of a pushed
commit, copied over OS Login SSH.

On the operator machine:

```sh
cd "$ATC_CHECKOUT" && export REL=$(git rev-parse --short HEAD)
git archive --format=tar.gz --prefix=atc-$REL/ -o /tmp/atc-$REL.tar.gz HEAD
gcloud compute scp /tmp/atc-$REL.tar.gz deploy/.env deploy/keys/atc.pem deploy/keys/coder.pem deploy/keys/reviewer.pem \
  $VM:~/ --zone=$ZONE --project $PROJECT
rm /tmp/atc-$REL.tar.gz
```

On the VM (`REL` = the same short sha):

```sh
tar -xzf ~/atc-$REL.tar.gz -C /srv/atc/releases && mv /srv/atc/releases/atc-$REL /srv/atc/releases/$REL
ln -sfn /srv/atc/releases/$REL /srv/atc/current
install -m 0600 ~/.env /srv/atc/shared/.env && shred -u ~/.env
sudo install -o 10001 -g 10001 -m 0400 ~/atc.pem ~/coder.pem ~/reviewer.pem /srv/atc/shared/keys/
shred -u ~/atc.pem ~/coder.pem ~/reviewer.pem ~/atc-$REL.tar.gz
sudo chown 10001:10001 /srv/atc/shared/keys && sudo chmod 0500 /srv/atc/shared/keys
```

(The `atc` container runs as uid 10001 and reads the keys through a
read-only mount; nobody else on the VM can read them without sudo.)

- **Check**: `ls -la /srv/atc/shared` → `.env` `-rw------- <you>`; `sudo ls -la /srv/atc/shared/keys` → three
  `-r-------- 10001 10001` files; `ls ~` shows none of them left.
- **Rollback**: `shred -u /srv/atc/shared/.env`, `sudo rm -rf /srv/atc/shared/keys`; rotate any value you believe leaked (github-apps.md §Rotation).

## 8. Production values in `.env` — RESTRICTED (secrets)

The copied `.env` holds the App ids, slugs, webhook secrets and OAuth client
from the local setup. Set the production-only variables **on the VM**; fresh
secrets are generated there and never displayed.

```sh
cd /srv/atc/shared
setv() { grep -q "^$1=" .env && sed -i "s|^$1=.*|$1=$2|" .env || printf '%s=%s\n' "$1" "$2" >> .env; }
setv ATC_API_HOST api.autop.dev
setv ATC_PUBLIC_URL https://api.autop.dev
setv ATC_WEB_ORIGIN https://app.autop.dev
setv ATC_DB_PASSWORD "$(openssl rand -hex 32)"        # before the first boot: PostgreSQL is initialised with it
setv ATC_SESSION_SECRET "$(openssl rand -hex 32)"     # production sessions never share the local secret
setv ATC_PRIVATE_KEY_PATH /srv/atc/keys/atc.pem
setv ATC_CODER_PRIVATE_KEY_PATH /srv/atc/keys/coder.pem
setv ATC_REVIEWER_PRIVATE_KEY_PATH /srv/atc/keys/reviewer.pem
setv ATC_KEYS_DIR /srv/atc/shared/keys
setv ATC_ENV_FILE /srv/atc/shared/.env
setv ATC_BACKUP_BUCKET gs://<backup-bucket>
setv ATC_BACKUP_AGE_RECIPIENT <AGE_RECIPIENT from step 4: public key>
setv ATC_BACKUP_UPLOAD gcs
setv ATC_BACKUP_AT 03:15
setv ATC_WEB_CONCURRENCY 1
cut -d= -f1 .env | sort                                # names only: review the list
grep -cE '^(ATC_GITHUB_API_URL|ATC_GITHUB_WEB_URL|AUTOPILOT_|GH_TOKEN|GITHUB_TOKEN)' .env   # must print 0
```

The variables that must be present (names): `ATC_API_HOST ATC_PUBLIC_URL
ATC_WEB_ORIGIN ATC_DB_USER ATC_DB_PASSWORD ATC_DB_NAME ATC_SESSION_SECRET
ATC_APP_ID ATC_APP_SLUG ATC_PRIVATE_KEY_PATH ATC_WEBHOOK_SECRET ATC_CLIENT_ID
ATC_CLIENT_SECRET ATC_CODER_APP_ID ATC_CODER_APP_SLUG ATC_CODER_BOT_USER_ID
ATC_CODER_PRIVATE_KEY_PATH ATC_CODER_WEBHOOK_SECRET ATC_REVIEWER_APP_ID
ATC_REVIEWER_APP_SLUG ATC_REVIEWER_PRIVATE_KEY_PATH ATC_REVIEWER_WEBHOOK_SECRET
ATC_KEYS_DIR ATC_ENV_FILE ATC_BACKUP_BUCKET ATC_BACKUP_AGE_RECIPIENT
ATC_BACKUP_UPLOAD ATC_BACKUP_AT` (+ optional tunables). The plane refuses to
start if a provider key, PAT or `AUTOPILOT_*` variable is present (boundary
check).

- **Check**: `docker compose -f /srv/atc/current/deploy/compose.yml --env-file /srv/atc/shared/.env --profile prod config -q` exits 0.
- **Rollback**: edit the variable again. `ATC_DB_PASSWORD` cannot change after the first boot without `ALTER ROLE` inside PostgreSQL.

## 9. DNS for the API — RESTRICTED (DNS)

Cloudflare → `autop.dev` → DNS → Add record: type **A**, name **`api`**,
IPv4 **`$API_IP`**, proxy status **DNS only** (grey cloud), TTL Auto.
(DNS-only is required: Caddy obtains its certificate by answering the ACME
challenge itself, and D15 keeps Cloudflare out of the path.)

- **Check**: `dig +short api.autop.dev @1.1.1.1` → `$API_IP` (allow a few minutes).
- **Rollback**: delete the record.

## 10. First boot — RESTRICTED (production deploy)

On the VM:

```sh
export REL=$(basename "$(readlink /srv/atc/current)") ATC_TAG=$REL
DC="docker compose -f /srv/atc/current/deploy/compose.yml --env-file /srv/atc/shared/.env --profile prod"
time $DC build                                      # builds atc + backup images on the VM, tagged $REL
start=$(date +%s); $DC up -d
until curl -fsS https://api.autop.dev/readyz; do sleep 2; done; echo " ready after $(( $(date +%s) - start ))s"
```

Target (FR-042/SC): HTTPS readiness under 5 minutes from `up`. The local
rehearsal reached it in 13.7 s with built images; on the micro expect the
image build (~40 s locally without cache, several minutes on the micro) plus
the first ACME issuance (seconds).

- **Check**:
  - `curl -fsS https://api.autop.dev/readyz` → `{"status":"ready",…}`; `/healthz` → `ok`.
  - `$DC ps` → postgres/atc/caddy/backup `Up (healthy)` (backup `Up`), migrate `Exited (0)`.
  - `$DC logs migrate | tail -1` → `database migration complete: … schema revision 4`.
  - `curl -sI https://api.autop.dev/healthz | grep -i strict-transport` → `max-age=31536000`.
  - `curl -s -o /dev/null -w '%{http_code}\n' http://api.autop.dev/healthz` → `308` (HTTP→HTTPS).
  - `$DC logs atc | tail -5` → one JSON object per line; `$DC logs caddy | grep -c '"uri":"[^"]*?[^[]'` → `0` (no raw query strings).
  - `nc -vz $API_IP 5432` from your machine → refused/timeout (PostgreSQL not exposed).
  - `free -m` → swap used ≈ 0; `docker stats --no-stream` → each service well under its limit.
- **Rollback**: `$DC down` (keeps volumes). A failed first boot has no data to lose:
  `$DC down -v` and start again.

## 11. GitHub App settings for production — RESTRICTED (App settings)

At `https://github.com/organizations/autop-dev/settings/apps/<slug>`:

| App | Field | Value |
|---|---|---|
| `autop-atc` | Callback URL | `https://api.autop.dev/auth/github/callback` (keep the local one as a second callback only if you still sign in locally) |
| `autop-atc` | Setup URL | `https://app.autop.dev/setup` (the console routes it to Organisations), Redirect on update: on |
| `autop-atc` | Webhook URL | `https://api.autop.dev/webhooks/github/atc` (secret unchanged: it is `ATC_WEBHOOK_SECRET`) |
| `autop-coder` | Webhook URL | `https://api.autop.dev/webhooks/github/coder` |
| `autop-reviewer` | Webhook URL | `https://api.autop.dev/webhooks/github/reviewer` |

Pending operator decisions that touch the same pages:

- **D40 (decided, not yet applied)**: `autop-coder` → Permissions → Repository → **Checks: Read-only**, **Actions: Read-only** → Save; then
  `autop-dev` → Settings → GitHub Apps → Autop Coder → *Configure* → accept the new permissions.
- **D45 (open)**: only if you approve it — `autop-atc` → **Commit statuses: Read and write**, then accept on the installation.
  Until then `Autop / …` statuses are skipped with a recorded reason.

Webhook redelivery test, per App: *Advanced* → *Recent Deliveries* → pick
the latest delivery → **Redeliver**.

ATC normally performs this recovery itself. On startup and every minute it
uses each App's JWT to scan at most 300 delivery metadata records from the last
three days. A failed GUID is requested at most three times, with 1, 5 and 30
minute backoff; each pass requests at most ten. A successful attempt or a GUID
already present in `webhook_deliveries` ends recovery. The durable
`webhook_redeliveries` row makes these limits safe across concurrent schedulers
and restarts. A final give-up is logged as `webhook redelivery gave up` with
only the App, GUID and event name; inspect that App's *Recent Deliveries* page
before deciding whether to redeliver manually. The list endpoint's metadata is
stored, never its payload.

Late recovered installation and repository-grant events are reconciled from
GitHub's current installation state. Repository and organisation-rename facts
with a newer local update are recorded as superseded, so an old replay cannot
undo newer state. Work-event paths retain their live GitHub reads and durable
job/action deduplication, and `X-GitHub-Delivery` remains the final process-once
guard for every event.

- **Check**: the redelivery shows response **200** with `{"outcome": …}`
  (`duplicate`, `ignored` or a real outcome); `$DC logs atc | tail` shows no
  `invalid signature`. A **401** means the App's webhook secret and `.env`
  disagree; **503** means `/readyz` is failing.
- **Rollback**: restore the previous URLs (local development then needs them back anyway).

## 12. Backups: first run and restore drill — RESTRICTED

On the VM, a backup now (the scheduled one runs daily at `ATC_BACKUP_AT` UTC):

```sh
time $DC run --rm backup once
```

- **Check**: output ends with `uploaded gs://<backup-bucket>/atc/atc-<stamp>.dump.age`; from your machine
  `gcloud storage ls -l gs://$BUCKET/atc/` lists it. A `403` means the SA binding (§3) or scopes (§5) are wrong.

Restore drill **on the operator machine** (the private key never goes to the
VM; this also proves the off-host copy is restorable). Time it — the targets
are 24 h RPO and **4 h RTO**; the rehearsal restored a 121 MB database in 3.4 s.

```sh
mkdir -p ~/atc-drill && cd ~/atc-drill
gcloud storage cp "$(gcloud storage ls gs://$BUCKET/atc/ | sort | tail -1)" .
docker run -d --rm --name atc-drill-pg -e POSTGRES_PASSWORD=drill postgres:17
sleep 5 && docker exec atc-drill-pg createdb -U postgres atc_restore
time (age -d -i ~/.config/autop/atc-backup.agekey atc-*.dump.age \
  | docker exec -i atc-drill-pg pg_restore -U postgres -d atc_restore --no-owner --no-privileges --exit-on-error)
docker exec atc-drill-pg psql -U postgres -d atc_restore -Atc \
  "SELECT string_agg(version::text, ',') FROM schema_migrations; SELECT count(*) FROM tenants; SELECT count(*) FROM webhook_deliveries;"
docker rm -f atc-drill-pg && rm -f ~/atc-drill/atc-*.dump.age
```

- **Check**: migrations `1,2,3,4`; counts match `$DC exec -T postgres psql -U atc -d atc -Atc "SELECT count(*) FROM webhook_deliveries"` on the VM (± deliveries since the dump).
- Record the timings in `DECISIONS.md` (phase 6 record).

Daily check (until alerting exists): `gcloud storage ls -l gs://$BUCKET/atc/ | tail -2` — newest object younger than 26 h.

## 13. Console site `app.autop.dev` — RESTRICTED (Firebase site, deploy, DNS)

```sh
cd ../web && git pull --ff-only && npm ci
firebase hosting:sites:create autopilot-app --project $PROJECT      # site id per plan; see DECISIONS open item
npm run test:hosting                                                 # production build under firebase.json
firebase hosting:channel:deploy alpha-check --only app --expires 1d --project $PROJECT
```

Open the preview URL it prints: the sign-in page must render and show the
API status (it calls `https://api.autop.dev`; CORS admits only
`https://app.autop.dev`, so a preview origin shows the API as unreachable —
expected; check the page itself and its CSP header). Then:

```sh
firebase deploy --only hosting:app --project $PROJECT               # predeploy runs npm run build:prod
```

Custom domain: Firebase console → Hosting → site `autopilot-app` → *Add
custom domain* → `app.autop.dev` → it shows the DNS records to add. In
Cloudflare add **exactly those** records (for a subdomain: an `A` record
`app` → the address Firebase shows, and/or the `TXT` ownership record), **DNS
only**. Firebase provisions the certificate (minutes to an hour).

- **Check**: `curl -sI https://app.autop.dev/ | grep -i -e content-security -e cache-control` →
  CSP with `connect-src https://api.autop.dev`, `no-cache`; `https://app.autop.dev/projects` returns the app (SPA rewrite);
  the page shows **API … ok**.
- **Rollback**: `firebase hosting:rollback` (Console → Hosting → release history) or disable the site;
  remove the Cloudflare records.

## 14. Landing "Sign in" link — RESTRICTED (deploy)

Only after §13 works (the link must not be dead). Review and merge
`autop-dev/landing#8` (`feat/app-sign-in-link`; it also brings the Hosting
config from #7 to `main`), then:

```sh
cd ../landing && git checkout main && git pull --ff-only && npm ci && npm run test:site
firebase deploy --only hosting --project $PROJECT                    # default site: autop.dev
```

- **Check**: `https://autop.dev` shows **Sign in** in the header → opens `https://app.autop.dev`;
  `curl -sI https://autop.dev | grep -i content-security` unchanged.
- **Rollback**: Hosting release history → roll back the default site.

## 15. Runner on the Mac mini (container) — operator machine

Console → Runners → *Create runner* (`<runner-name>`, repo `autop-dev/atc-alpha`,
runtime `claude`) → copy the one-time enrollment token, then on the Mac mini:

```sh
curl -fsSL https://autop.dev/install.sh | sh
```

Run it **as the user that installed Docker**, or make Docker's CLI plugins
visible to the runner's user first: Docker Desktop installs the `compose`
plugin into `$HOME/.docker/cli-plugins`, so under a different user the wizard's
preflight reports `compose: Docker Compose 2.24 or newer is required (found
nothing)` while `docker` itself looks present. (Observed in the installer
rehearsal with a relocated `HOME`.) Either install the plugin system-wide
(`/usr/local/lib/docker/cli-plugins`) or run as Docker's own user.

Answers to give the wizard, all Mac-mini-specific:

- Enrollment token: paste the one copied from the console above.
- Clones directory: a repository-relative sibling (e.g. `../repos`) — ensure
  the checkout's parent directory is shared with Colima
  (`~/.colima/default/colima.yaml`, `mounts:`), so a directory
  outside it is invisible to the container. `~/.autop` needs to be added to
  those same mounts (writable) before the wizard's container step can pull
  or write anything; `colima restart` after editing them (restarts every
  container on this machine; do it when that is acceptable).
- Missing clone of `autop-dev/atc-alpha`: let the wizard run the `git clone`
  it prints (HTTPS remote).
- Agent login: no existing `~/.config/autop/agent.env`, `claude` is on
  `<operator-host>`, so accept the offer to run `claude setup-token`.
- Execution mode: accept the container default.
- Boot persistence (FR-045): the wizard runs `brew services start colima` for
  you; still set macOS automatic login for this user by hand (System
  Settings → Users & Groups) so the login session — and Colima — come back
  after a power loss.

- **Check**: `docker compose -f ~/.autop/container/compose.yml logs runner |
  grep registered` → `repos=['autop-dev/atc-alpha'] runtimes=['claude']`;
  console → Runners → `<runner-name>` online. Reboot `<operator-host>` once →
  online again without intervention.
- **Rollback**: `docker compose -f ~/.autop/container/compose.yml stop`
  (drain); console → revoke the runner.

## 16. Alpha acceptance (spec alpha definition, SC-006)

Before starting, note the Autopilot receiver's state: `lsof -nP -iTCP:8787 -sTCP:LISTEN`
(process and PID) and that its four projects are being served as usual. Autop
must not change either.

| # | Do | Expect |
|---|---|---|
| 1 | Open `https://autop.dev` → **Sign in** → `https://app.autop.dev` → *Sign in with GitHub* as `<operator-login>` | GitHub's authorise page for **Autop ATC**; back on the console Overview as `<operator-login>`; a `__Host-atc_session` cookie on `api.autop.dev` |
| 2 | Organisations | `autop-dev` linked (you are an owner), three installations active, `autop-dev/atc-alpha` covered by all three |
| 3 | Projects → *New project* → org `autop-dev` → the wizard's **Create `atc-alpha-autopilot`** link (D41) → create the repo on GitHub (private) → add it to each App's installation (the wizard links each *Configure* page) → *Refresh repositories* | `atc-alpha-autopilot` preselected as control repo once all three Apps cover it |
| 4 | Finish: name `atc-alpha`, board **#1** (`<board-node-id>`), repos `autop-dev/atc-alpha`, control repo `atc-alpha-autopilot` | project active; *Settings* → config `{"agents": {"flows": {"pr_review": {"runtime": "claude"}}}}` saves without problems (pr_review is opt-in, D43); *Routing* shows implement and pr_review routed to `claude` |
| 5 | Runners: `<runner-name>` from §15 | online, capabilities `autop-dev/atc-alpha` + `claude` |
| 6 | In `autop-dev/atc-alpha` file a small, well-specified issue (e.g. "Add a `CONTRIBUTING.md` describing how to run the tests"); add it to board #1 with **Status Todo, Priority P1** | card visible in the console's read-only board |
| 7 | Project page → **Sweep now** (or wait `scheduler.poll_minutes`) | an `implement` job appears, is claimed by `<runner-name>`, its live log streams in Jobs; the card moves **Todo → In Progress** (as `autop-atc[bot]`) |
| 8 | Wait for the job to finish | a PR from `feat/issue-<n>` authored by **`autop-coder[bot]`**, labelled `autop`, linking the issue; the plane marks it ready (`autop-atc[bot]`); the card moves to **Ready for Review**; the job's outcome is `succeeded` |
| 9 | Watch Jobs | a `pr_review` job runs on `<runner-name>`; **`autop-reviewer[bot]`** posts one review (APPROVE or REQUEST_CHANGES) bound to the PR head, with the `<!-- autop-verdict job=… -->` marker; a REQUEST_CHANGES round triggers `address_review` |
| 10 | Receiver check | `lsof -nP -iTCP:8787 -sTCP:LISTEN` shows the same process/PID as before; its projects still processed normally |

Record the outcome (timestamps, job ids, PR URL, any deviation) in
`specs/001-atc-platform/DECISIONS.md` as the phase 6 / alpha record.

If a step fails: the job detail shows the outcome and plane actions; `$DC logs atc`
on the VM shows the plane side (JSON, scrubbed); `docker compose logs runner`
on the Mac mini the runner side. Escalations appear under the project.

---

## Recovery (VM lost or database corrupt) — RESTRICTED

1. New VM: §5–§8 (the same static IP keeps DNS valid), then build and start
   **only the database** — not `migrate`, not `atc`, so nothing writes before
   the restore: `$DC build && $DC up -d postgres`.
2. Stream the newest backup from your machine into it (the key stays with you):
   ```sh
   gcloud storage cp "$(gcloud storage ls gs://$BUCKET/atc/ | sort | tail -1)" ~/atc-restore.dump.age
   age -d -i ~/.config/autop/atc-backup.agekey ~/atc-restore.dump.age | gcloud compute ssh $VM --zone=$ZONE --project $PROJECT -- \
     'docker exec -i atc-postgres-1 sh -c "pg_restore -U \$POSTGRES_USER -d \$POSTGRES_DB --no-owner --no-privileges --clean --if-exists --exit-on-error"'
   shred -u ~/atc-restore.dump.age
   ```
3. `$DC up -d` (migrate applies anything newer than the dump), then §10 checks.
   Runners reconnect by themselves; jobs leased at the time of the loss are
   reconciled by the plane (D49). Webhooks GitHub could not deliver meanwhile:
   redeliver from each App's *Recent Deliveries*.

## Signup allowlist and waitlist (D99)

`ATC_SIGNUP_ALLOWLIST` decides who may register. It is a repository Actions
variable (C46), not a VM edit. Unset: open signup. Set: only the listed
GitHub logins may create a tenant; anyone else who signs in is recorded in the
`waitlist` table and sees a "you're on the waitlist" notice. People who
already have a tenant keep signing in regardless of the list. GitHub variables
cannot be empty, so a closed signup lists at least the operator's login.
The normal admission route is the console's `/admin/waitlist` page, available
only to the platform administrator with GitHub user id `14872445`, regardless
of that account's current login. `ATC_SIGNUP_ALLOWLIST` remains the bootstrap
for that administrator and a **RESTRICTED** manual fallback; changing it
redeploys production.

```sh
# Who is waiting (oldest first), on the VM:
cd /srv/atc/shared
export ATC_TAG=$(basename "$(readlink /srv/atc/current)" | cut -c1-40)
DC="sudo -E docker compose --project-name atc -f /srv/atc/current/deploy/compose.yml --env-file /srv/atc/shared/.env --profile prod"
$DC exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c \
  "SELECT login, name, attempts, first_seen_at, last_seen_at FROM waitlist ORDER BY first_seen_at"'

# Manual fallback (operator machine): comma-separated logins, then redeploy main.
gh variable set ATC_SIGNUP_ALLOWLIST -R autop-dev/atc --body "<operator-login>,<approved-login>"
gh workflow run ci.yml -R autop-dev/atc --ref main
```

- **Check**: the `deploy ATC` job is green (a malformed login fails it before
  the API stops, naming the variable, never the login); `$DC logs atc` shows
  the startup line
  `settings: Settings(… signup=allowlist …)`; the approved user signs in and
  their waitlist row disappears.
- **Rollback**: set the previous value and redeploy;
  `gh variable delete ATC_SIGNUP_ALLOWLIST -R autop-dev/atc` and redeploy to
  reopen signup.

## Workspace Viewer access — RESTRICTED

Viewer access is a manual, operator-only production action. A grant does not
admit a person to the alpha, create an account, or grant GitHub organisation or
repository access. Complete these prerequisites in order:

1. Obtain the workspace owner's approval for the named person and workspace.
2. Verify the target's immutable numeric GitHub user id with the owner and the
   target; do not use a mutable login as the grant key.
3. Admit the target through the signup allowlist procedure above, under its
   separate authorization, and deploy that configuration.
4. Have the target complete their own first GitHub sign-in. The command only
   accepts an existing registered identity; it never bypasses the allowlist.
5. Inspect the exact workspace, target id and intended owner id before grant.

Run these commands only on the production VM as an authorized operator. The
one-off container uses the `migrate` service's deployment-owned
`ATC_DATABASE_URL`; it does not receive the plane's GitHub App credentials.
Never paste a database URL, token or other credential into a command argument.
Set the non-secret ids below from the approved request:

```sh
cd /srv/atc/shared
export ATC_TAG=$(basename "$(readlink /srv/atc/current)" | cut -c1-40)
DC="sudo -E docker compose --project-name atc -f /srv/atc/current/deploy/compose.yml --env-file /srv/atc/shared/.env --profile prod"
export WORKSPACE_ID=<workspace-uuid> TARGET_GITHUB_ID=<numeric-id> OWNER_GITHUB_ID=<numeric-id>

$DC run --rm --no-deps \
  -v /srv/atc/current/scripts:/srv/atc/scripts:ro \
  migrate python scripts/workspace_access.py inspect \
  --workspace-id "$WORKSPACE_ID" --github-user-id "$TARGET_GITHUB_ID" \
  --owner-github-user-id "$OWNER_GITHUB_ID"

$DC run --rm --no-deps \
  -v /srv/atc/current/scripts:/srv/atc/scripts:ro \
  migrate python scripts/workspace_access.py grant \
  --workspace-id "$WORKSPACE_ID" --github-user-id "$TARGET_GITHUB_ID" \
  --owner-github-user-id "$OWNER_GITHUB_ID" --operator '<operator-id>' \
  --reason '<approved reason>'
```

Confirm that inspect reports the target's current login and numeric id before
granting. `result: changed` records one audit transition; repeating the same
grant reports `unchanged` and adds no transition audit. Revoke uses the same
scope and requires a new reason:

```sh
$DC run --rm --no-deps \
  -v /srv/atc/current/scripts:/srv/atc/scripts:ro \
  migrate python scripts/workspace_access.py revoke \
  --workspace-id "$WORKSPACE_ID" --github-user-id "$TARGET_GITHUB_ID" \
  --owner-github-user-id "$OWNER_GITHUB_ID" --operator '<operator-id>' \
  --reason '<approved revoke reason>'
```

A changed revoke removes access at the next authorization check; it does not
expire the person's session or erase data already delivered. For an accidental
revoke, obtain owner approval again, repeat identity verification and run a new
grant with a recovery reason. Do not edit membership or audit rows directly;
the revoke remains part of the audit history. Implementation, deploy, OAuth and
migrations never run these commands automatically, and this procedure does not
authorize a live grant.

## Configuration and secrets (C46) — RESTRICTED (secrets, IAM)

Each release renders the VM's `shared/.env` and `shared/keys/*.pem`
(`deploy/render_env.py`): secrets from Secret Manager, read by the VM identity
`<vm-service-account>`; everything else from the repository's `ATC_*` Actions
variables.
Names and the split: [CI.md](CI.md#configuration-and-secrets-c46). Edits made
on the VM are overwritten by the next release.

**One-time move from the hand-written `.env`** (operator machine; values are
piped from the VM and never displayed). Do this *before* merging the C46
change: a release without them fails at rendering, before the API stops.

```sh
export PROJECT=<project-id> ZONE=us-central1-a VM=<vm-name>
VM_SA=<vm-service-account>@$PROJECT.iam.gserviceaccount.com
vm() { gcloud compute ssh $VM --zone=$ZONE --project $PROJECT --tunnel-through-iap --command "$1"; }
vm 'sudo cp -p /srv/atc/shared/.env /srv/atc/shared/.env.pre-c46'   # rollback copy
gcloud services enable secretmanager.googleapis.com --project $PROJECT

for pair in ATC_DB_PASSWORD:atc-db-password ATC_SESSION_SECRET:atc-session-secret \
    ATC_WEBHOOK_SECRET:atc-webhook-secret ATC_CLIENT_SECRET:atc-client-secret \
    ATC_CODER_WEBHOOK_SECRET:atc-coder-webhook-secret \
    ATC_REVIEWER_WEBHOOK_SECRET:atc-reviewer-webhook-secret; do
  vm "sudo sed -n 's/^${pair%%:*}=//p' /srv/atc/shared/.env" | tr -d '\n' \
    | gcloud secrets create "${pair#*:}" --project $PROJECT --replication-policy=automatic --data-file=-
done
for pair in atc.pem:atc-private-key coder.pem:atc-coder-private-key reviewer.pem:atc-reviewer-private-key; do
  vm "sudo cat /srv/atc/shared/keys/${pair%%:*}" \
    | gcloud secrets create "${pair#*:}" --project $PROJECT --replication-policy=automatic --data-file=-
done
for id in atc-db-password atc-session-secret atc-webhook-secret atc-client-secret \
    atc-coder-webhook-secret atc-reviewer-webhook-secret \
    atc-private-key atc-coder-private-key atc-reviewer-private-key; do
  gcloud secrets add-iam-policy-binding $id --project $PROJECT \
    --member=serviceAccount:$VM_SA --role=roles/secretmanager.secretAccessor
done

# Non-secret values become repository variables (review the file: no secrets).
vm "sudo grep -E '^ATC_(API_HOST|PUBLIC_URL|WEB_ORIGIN|DB_USER|DB_NAME|APP_ID|APP_SLUG|CLIENT_ID|CODER_APP_ID|CODER_APP_SLUG|CODER_BOT_USER_ID|REVIEWER_APP_ID|REVIEWER_APP_SLUG|BACKUP_[A-Z_]+|WEB_CONCURRENCY|DB_POOL_SIZE|SESSION_TTL_SECONDS|EVENT_RETENTION_DAYS|RUNNER_[A-Z_]+|PROVIDER_FALLBACK_COOLDOWN_SECONDS|SIGNUP_ALLOWLIST)=' /srv/atc/shared/.env" > ~/atc-vars.env
cat ~/atc-vars.env   # compare with the old .env: any other ATC_* tunable set there belongs here too
gh variable set -R autop-dev/atc -f ~/atc-vars.env && rm ~/atc-vars.env
```

If a value in the old `.env` was quoted, strip the quotes from that secret or
variable: the renderer quotes values itself.

- **Check**: `gcloud secrets list --project $PROJECT` lists the nine ids;
  `gcloud secrets get-iam-policy atc-session-secret --project $PROJECT` names
  only `<vm-service-account>` as accessor; `gh variable list -R autop-dev/atc` has no secret
  name. After the first C46 release, the variable *names* match:
  `vm 'diff <(sudo cut -d= -f1 /srv/atc/shared/.env.pre-c46 | sort) <(sudo grep -v "^#" /srv/atc/shared/.env | cut -d= -f1 | sort)'`
  prints nothing (or only intended changes), webhooks deliver (each App's
  *Recent Deliveries* shows 202) and sign-in works.
- **Rotation**: `gcloud secrets versions add <id> --data-file=-`, then
  redeploy (`gh workflow run ci.yml -R autop-dev/atc --ref main`);
  `ATC_DB_PASSWORD` still needs `ALTER ROLE` first (§8).
- **Rollback**: revert the C46 change on main. The rendered `.env` stays valid
  for the old release script; `.env.pre-c46` is the hand-written original.

## Agent diagnostics: `atc-diag` (D104) — RESTRICTED (IAM, VM)

A coding agent collects production evidence (logs, container state, job
rows) as the service account `<diagnostic-service-account>`, never as the
operator. The account
has plain OS Login (no sudo, not in `docker`), so it cannot read
`shared/.env` or the App keys; sshd forces every login of it into
`sudo /usr/local/bin/atc-diag …`, whose fixed verbs are read-only
(`deploy/diag/atc-diag`, header lists them; SQL runs in `BEGIN READ ONLY`).
No shell, no TTY, no forwarding.

**1. Service account and key** (operator machine):

```sh
export PROJECT=<project-id> ZONE=us-central1-a VM=<vm-name>
D=<diagnostic-service-account>@$PROJECT.iam.gserviceaccount.com
gcloud iam service-accounts create <diagnostic-service-account> --project $PROJECT --display-name "Agent diagnostics (read-only)"
gcloud compute instances add-iam-policy-binding $VM --zone $ZONE --project $PROJECT \
  --member serviceAccount:$D --role roles/compute.osLogin          # never osAdminLogin
gcloud projects add-iam-policy-binding $PROJECT \
  --member serviceAccount:$D --role roles/iap.tunnelResourceAccessor
gcloud iam service-accounts add-iam-policy-binding <vm-service-account>@$PROJECT.iam.gserviceaccount.com \
  --project $PROJECT --member serviceAccount:$D --role roles/iam.serviceAccountUser
# `gcloud compute ssh` reads project and instance metadata first; osLogin does
# not grant that. Exactly those two reads, not roles/compute.viewer.
gcloud iam roles create atcDiagSsh --project $PROJECT --stage GA \
  --title "atc-diag SSH lookup" --permissions compute.projects.get,compute.instances.get
gcloud projects add-iam-policy-binding $PROJECT \
  --member serviceAccount:$D --role projects/$PROJECT/roles/atcDiagSsh
(umask 077; gcloud iam service-accounts keys create ~/.config/autop/atc-diag.json --iam-account $D)
echo "sa_$(gcloud iam service-accounts describe $D --project $PROJECT --format='value(uniqueId)')"  # its OS Login user
```

**2. On the VM** (as the operator, after a release that contains
`deploy/diag/`). Copy, never symlink: the release tree is writable by the
operator account, `/usr/local/bin` is not.

```sh
U=sa_<uniqueId from step 1>
sudo install -o root -g root -m 0755 /srv/atc/current/deploy/diag/atc-diag /usr/local/bin/atc-diag
echo "$U ALL=(root) NOPASSWD: /usr/local/bin/atc-diag" | sudo tee /etc/sudoers.d/atc-diag >/dev/null
sudo chmod 0440 /etc/sudoers.d/atc-diag && sudo visudo -cf /etc/sudoers.d/atc-diag
sudo tee /etc/ssh/sshd_config.d/60-atc-diag.conf >/dev/null <<EOF
Match User $U
    ForceCommand /usr/bin/sudo -n /usr/local/bin/atc-diag \$SSH_ORIGINAL_COMMAND
    PermitTTY no
    AllowTcpForwarding no
    AllowAgentForwarding no
    AllowStreamLocalForwarding no
    X11Forwarding no
    PermitTunnel no
Match all
EOF
sudo sshd -t && sudo systemctl reload ssh
```

**3. Agent machine**: a gcloud configuration holding only this key, and a
wrapper that is the agent's single entry point.

```sh
export CLOUDSDK_CONFIG=~/.config/autop/gcloud-diag
gcloud auth activate-service-account --key-file ~/.config/autop/atc-diag.json
gcloud config set project <project-id>
~/.config/autop/bin/atc-diag sha          # wrapper: gcloud compute ssh --tunnel-through-iap … --command "<verb> <args>"
```

- **Check**: `atc-diag sha` prints the running commit; `atc-diag mem` shows
  RAM, swap and major faults per service (a service swapping near its limit
  is the memory alarm, deploy/README.md); `atc-diag job
  <uuid>` prints JSON; `gcloud compute ssh … --command id` (as the account)
  answers `atc-diag: unknown verb`; `--command "logs; id"` is refused;
  an interactive `gcloud compute ssh` gets no shell.
- **Upgrade**: after a release that changes `deploy/diag/atc-diag`, repeat
  the `install` line (the copy in `/usr/local/bin` does not follow releases).
- **Rollback / leak**: `gcloud iam service-accounts keys delete <key-id>
  --iam-account $D` (or `disable` the account), then `sudo rm
  /etc/sudoers.d/atc-diag /etc/ssh/sshd_config.d/60-atc-diag.conf
  /usr/local/bin/atc-diag && sudo systemctl reload ssh`.

## Updating the plane

D90 (2026-09-29) authorizes automatic updates of this existing VM from main.
Merge a PR whose gates passed into `main`, then follow the `deploy ATC` job; a
push to main runs only that job (C80). A workflow dispatch on current main
reruns the gates and the release side by side; old commit reruns skip
deployment.
See [CI.md](CI.md) for the exact release sequence, IAM scope and recovery.

Infrastructure changes elsewhere in this runbook remain restricted. For manual
recovery, use the release directory printed by CI and the recovery procedure
above. Never start an older image against a successfully migrated newer schema.

## PostgreSQL minor update — RESTRICTED (production database)

`postgres` is pinned by digest in `compose.yml` and `release.sh` never
recreates it, so a merged digest bump reaches the backup image at the next
release but the server only when you run this. Minor releases of the same
major keep the data directory format; check the new image's Debian release
(and so its glibc) matches the running one, or text indexes may need a
`REINDEX` after a collation change.

```sh
# On the VM, after the digest-bump PR has deployed (atc-diag sha = its merge).
cd /srv/atc/shared
export ATC_TAG=$(basename "$(readlink /srv/atc/current)" | cut -c1-40)
DC="sudo -E docker compose --project-name atc -f /srv/atc/current/deploy/compose.yml --env-file /srv/atc/shared/.env --profile prod"
IMAGE=$(sudo grep -m1 'image: postgres:' /srv/atc/current/deploy/compose.yml | awk '{print $2}')
sudo docker pull "$IMAGE"                 # no downtime yet
sudo atc-diag queue                       # wait until nothing is leased
$DC exec -T backup /usr/local/bin/backup.sh once   # fresh encrypted dump
$DC stop atc                              # scheduler and intake stop first
$DC up -d --no-deps --wait postgres       # recreates on the pinned image
$DC exec -T postgres postgres --version
sudo docker start atc-atc-1               # not `$DC start`: that also reruns any
                                          # kept migrate container's old image
```

- **Check**: `postgres --version` prints the new minor; `sudo atc-diag ps`
  shows postgres and atc `healthy` and postgres on the pinned digest;
  `https://api.autop.dev/readyz` answers 200. Webhooks GitHub sent while `atc`
  was stopped appear in `webhook_redeliveries` and are automatically requested
  after readiness returns. Use the App's *Recent Deliveries* page only to
  investigate a logged give-up.
- **Rollback**: a minor downgrade is also format-compatible: revert the PR,
  let it deploy, and repeat the steps above. If the server will not start on
  either image, follow *Recovery* above with the dump just taken.
