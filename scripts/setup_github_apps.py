"""Interactive operator setup for the three Autop GitHub Apps and the alpha tenant.

Run from the repo root with the project venv:

    .venv/bin/python scripts/setup_github_apps.py

Walks through, one step at a time, each skippable and safe to re-run:

  1. deploy/.env and deploy/keys/ exist (created from the example if missing)
  2. per App: App ID, webhook secret, (ATC only) OAuth client id/secret,
     private key file moved into deploy/keys/ and verified against GitHub
  3. alpha test repository in the tenant organisation
  4. the three Apps installed on that organisation (opens the install page,
     then verifies through the API)
  5. an organisation-owned Projects v2 board with the Status/Priority fields
     the Autopilot core expects, linked to the test repository

Secrets are read with hidden input and written only to deploy/.env (mode 600).
Nothing secret is ever printed. `gh` must be signed in as an owner of the org.
"""

from __future__ import annotations

import getpass
import glob
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
ENV = ROOT / "deploy" / ".env"
ENV_EXAMPLE = ROOT / "deploy" / ".env.example"
KEYS = ROOT / "deploy" / "keys"
ALPHA = ROOT / "deploy" / "alpha.local.json"

ORG = os.environ.get("ATC_SETUP_ORG", "autop-dev")

APPS = [
    # role, env prefix, default slug, pem file, needs oauth client
    ("atc", "ATC", "autop-atc", "atc.pem", True),
    ("coder", "ATC_CODER", "autop-coder", "coder.pem", False),
    ("reviewer", "ATC_REVIEWER", "autop-reviewer", "reviewer.pem", False),
]

STATUS_OPTIONS = ["Todo", "In Progress", "Ready for Review", "Blocked", "Done"]
PRIORITY_OPTIONS = ["P0", "P1", "P2", "P3"]


# ── console helpers ───────────────────────────────────────────────────────────


def say(msg: str = "") -> None:
    print(msg, flush=True)


def head(msg: str) -> None:
    say(f"\n\033[1m{msg}\033[0m")


def ask(prompt: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default else ""
    value = input(f"{prompt}{suffix}: ").strip()
    return value or (default or "")


def ask_secret(prompt: str, *, allow_empty: bool = False) -> str:
    while True:
        value = getpass.getpass(f"{prompt} (hidden): ").strip()
        if value or allow_empty:
            return value
        say("  a value is required (or answer 'n' at the step prompt to skip)")


def yes(prompt: str, default: bool = True) -> bool:
    d = "Y/n" if default else "y/N"
    v = input(f"{prompt} [{d}]: ").strip().lower()
    if not v:
        return default
    return v in ("y", "yes")


def gh(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True, check=check)


def gh_json(*args: str):
    out = gh(*args).stdout
    return json.loads(out) if out.strip() else None


# ── env file ──────────────────────────────────────────────────────────────────


def env_lines() -> list[str]:
    if not ENV.exists():
        ENV.write_text(ENV_EXAMPLE.read_text())
    os.chmod(ENV, 0o600)
    return ENV.read_text().splitlines()


def env_get(key: str) -> str:
    for line in env_lines():
        if line.startswith(f"{key}="):
            return line[len(key) + 1 :]
    return ""


def env_set(key: str, value: str) -> None:
    lines = env_lines()
    pat = re.compile(rf"^{re.escape(key)}=")
    out, hit = [], False
    for line in lines:
        if pat.match(line):
            out.append(f"{key}={value}")
            hit = True
        else:
            out.append(line)
    if not hit:
        out.append(f"{key}={value}")
    ENV.write_text("\n".join(out) + "\n")
    os.chmod(ENV, 0o600)


def is_placeholder(v: str) -> bool:
    return v in ("", "change-me") or v.startswith("age1...")


# ── github app verification ───────────────────────────────────────────────────


def app_jwt(app_id: str, pem: pathlib.Path) -> str:
    import jwt  # PyJWT, in requirements.txt

    now = int(time.time())
    return jwt.encode(
        {"iat": now - 60, "exp": now + 540, "iss": app_id},
        pem.read_text(),
        algorithm="RS256",
    )


def verify_key(app_id: str, pem: pathlib.Path) -> dict | None:
    """Mint an App JWT and fetch GET /app; proves the key belongs to app_id."""
    try:
        token = app_jwt(app_id, pem)
    except Exception as exc:  # noqa: BLE001
        say(f"  ✗ could not build a JWT from the key: {type(exc).__name__}")
        return None
    req = urllib.request.Request(
        "https://api.github.com/app",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "atc-setup",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        say(f"  ✗ GitHub rejected the key for App {app_id}: HTTP {exc.code}")
        return None


def public_app(slug: str) -> dict | None:
    try:
        return gh_json("api", f"/apps/{slug}")
    except subprocess.CalledProcessError:
        return None


def newest_download(slug: str) -> pathlib.Path | None:
    pattern = os.path.expanduser(f"~/Downloads/{slug}.*.private-key.pem")
    files = sorted(glob.glob(pattern), key=os.path.getmtime)
    return pathlib.Path(files[-1]) if files else None


def validate_pem(path: pathlib.Path) -> bool:
    try:
        from cryptography.hazmat.primitives import serialization

        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        from cryptography.hazmat.primitives.asymmetric import rsa

        return isinstance(key, rsa.RSAPrivateKey)
    except Exception:  # noqa: BLE001
        return False


# ── steps ─────────────────────────────────────────────────────────────────────


def step_files() -> None:
    head("Step 1 — local files")
    env_lines()
    KEYS.mkdir(parents=True, exist_ok=True)
    os.chmod(KEYS, 0o700)
    say(f"  {ENV.relative_to(ROOT)} ready (mode 600)")
    say(f"  {KEYS.relative_to(ROOT)}/ ready (mode 700)")
    if is_placeholder(env_get("ATC_SESSION_SECRET")) and yes(
        "  Generate ATC_SESSION_SECRET now?"
    ):
        env_set("ATC_SESSION_SECRET", os.urandom(32).hex())
        say("  ATC_SESSION_SECRET set")
    if is_placeholder(env_get("ATC_DB_PASSWORD")) and yes(
        "  Generate ATC_DB_PASSWORD now?"
    ):
        env_set("ATC_DB_PASSWORD", os.urandom(24).hex())
        say("  ATC_DB_PASSWORD set")


def step_app(
    role: str, prefix: str, default_slug: str, pem_name: str, oauth: bool
) -> None:
    head(f"Step 2 — {role}: {default_slug}")
    slug = ask("  App slug", env_get(f"{prefix}_APP_SLUG") or default_slug)
    env_set(f"{prefix}_APP_SLUG", slug)
    info = public_app(slug)
    if info:
        say(
            f"  found on GitHub: {info['name']} (id {info['id']}, owner {info['owner']['login']})"
        )
        default_id = str(info["id"])
    else:
        say("  (could not read the public App record; enter the ID by hand)")
        default_id = env_get(f"{prefix}_APP_ID")
    app_id = ask("  App ID", default_id)
    env_set(f"{prefix}_APP_ID", app_id)
    if prefix == "ATC_CODER":
        step_bot_user_id(prefix, slug)
    say(f"  settings: https://github.com/organizations/{ORG}/settings/apps/{slug}")

    # webhook secret
    current = env_get(f"{prefix}_WEBHOOK_SECRET")
    if current and not yes("  Webhook secret already set; replace it?", default=False):
        pass
    elif yes("  Generate a new webhook secret (you will paste it into GitHub)?"):
        secret = os.urandom(32).hex()
        env_set(f"{prefix}_WEBHOOK_SECRET", secret)
        say("  generated. Now on GitHub → the App → Webhook → 'Webhook secret':")
        say("  the value is on your clipboard if pbcopy is available.")
        try:
            subprocess.run(["pbcopy"], input=secret, text=True, check=True)
        except Exception:  # noqa: BLE001
            say("  (pbcopy unavailable; open deploy/.env in your editor to copy it)")
        input("  press Enter once saved on GitHub ")
    else:
        env_set(
            f"{prefix}_WEBHOOK_SECRET", ask_secret("  Paste the App's webhook secret")
        )
    say("  webhook secret: set")

    # oauth client (ATC only)
    if oauth:
        cid = ask(
            "  OAuth Client ID (from the App's General page)",
            env_get(f"{prefix}_CLIENT_ID"),
        )
        env_set(f"{prefix}_CLIENT_ID", cid)
        if env_get(f"{prefix}_CLIENT_SECRET") and not yes(
            "  Client secret already set; replace it?", default=False
        ):
            pass
        else:
            say(
                "  On GitHub → the App → 'Client secrets' → Generate a new client secret."
            )
            env_set(f"{prefix}_CLIENT_SECRET", ask_secret("  Paste the client secret"))
        say("  client secret: set")

    # private key
    dest = KEYS / pem_name
    env_set(f"{prefix}_PRIVATE_KEY_PATH", f"/srv/atc/keys/{pem_name}")
    if dest.exists() and not yes(
        f"  {dest.relative_to(ROOT)} exists; replace it?", default=False
    ):
        src = None
    else:
        say(
            "  On GitHub → the App → 'Private keys' → Generate a private key (downloads a .pem)."
        )
        guess = newest_download(slug)
        while True:
            path = ask("  Path to the downloaded .pem", str(guess) if guess else None)
            if not path:
                say("  skipped private key")
                src = None
                break
            src = pathlib.Path(path).expanduser()
            if src.is_file() and validate_pem(src):
                break
            say("  ✗ not an RSA private key PEM; try again (empty to skip)")
            guess = None
        if src:
            shutil.move(str(src), dest)
            os.chmod(dest, 0o600)
            say(f"  moved to {dest.relative_to(ROOT)} (mode 600)")

    if dest.exists():
        got = verify_key(app_id, dest)
        if got:
            ok = got.get("slug") == slug
            mark = "✓" if ok else "✗"
            say(
                f"  {mark} key verified: GitHub says this key belongs to '{got.get('slug')}'"
            )
            if not ok:
                say(
                    "  the key does not match the slug above — check which App you downloaded from"
                )
            perms = ", ".join(
                f"{k}:{v}" for k, v in sorted(got.get("permissions", {}).items())
            )
            say(f"  permissions: {perms or '(none)'}")
            events = ", ".join(got.get("events", [])) or "(installation only)"
            say(f"  events: {events}")


def step_bot_user_id(prefix: str, slug: str) -> None:
    """The bot account's user id: the default commit author (spec 027)."""
    try:
        bot = gh_json("api", f"/users/{slug}%5Bbot%5D")
    except subprocess.CalledProcessError:
        bot = None
    if bot and bot.get("id"):
        env_set(f"{prefix}_BOT_USER_ID", str(bot["id"]))
        say(
            f"  bot account: {slug}[bot] (user id {bot['id']}) — commits default to this author"
        )
    else:
        say("  (could not read the bot account; enter its user id by hand)")
        env_set(
            f"{prefix}_BOT_USER_ID",
            ask("  Bot account user id", env_get(f"{prefix}_BOT_USER_ID")),
        )


def step_repo() -> str | None:
    head("Step 3 — alpha test repository")
    if not yes("  Ensure a test repository exists in the organisation?"):
        return None
    name = ask("  Repository name", "atc-alpha")
    full = f"{ORG}/{name}"
    if gh("repo", "view", full, check=False).returncode == 0:
        say(f"  {full} exists")
    else:
        gh(
            "repo",
            "create",
            full,
            "--private",
            "--add-readme",
            "--description",
            "ATC alpha test repository",
        )
        say(f"  created {full} (private, with README)")
    return full


def step_installs(repo: str | None) -> dict[str, int]:
    head("Step 4 — App installations on the organisation")
    result: dict[str, int] = {}
    while True:
        try:
            data = gh_json("api", f"/orgs/{ORG}/installations")
        except subprocess.CalledProcessError as exc:
            say(
                "  ✗ cannot list installations; the gh token needs org admin (read) access"
            )
            say(f"    {exc.stderr.strip()[:200]}")
            return result
        installed = {i["app_slug"]: i for i in data.get("installations", [])}
        missing = []
        for _, prefix, default_slug, _, _ in APPS:
            slug = env_get(f"{prefix}_APP_SLUG") or default_slug
            if slug in installed:
                inst = installed[slug]
                result[slug] = inst["id"]
                sel = inst["repository_selection"]
                say(f"  ✓ {slug}: installed (id {inst['id']}, {sel} repositories)")
            else:
                missing.append(slug)
                say(f"  ✗ {slug}: not installed")
        if not missing:
            break
        if not yes("  Open the install page for each missing App now?"):
            break
        for slug in missing:
            url = f"https://github.com/apps/{slug}/installations/new"
            target = repo or "the test repo"
            say(f"  → {url}")
            say(f"    choose '{ORG}', 'Only select repositories', pick {target}")
            subprocess.run(["open", url], check=False)
        input("  press Enter after installing to re-check ")
    return result


def graphql(query: str, **variables) -> dict:
    args = ["api", "graphql", "-f", f"query={query}"]
    for k, v in variables.items():
        args += ["-f" if isinstance(v, str) else "-F", f"{k}={v}"]
    return gh_json(*args)


def step_board(repo: str | None) -> dict | None:
    head("Step 5 — organisation Projects v2 board")
    if not yes("  Ensure the alpha board exists with Status/Priority fields?"):
        return None
    title = ask("  Board title", "ATC Alpha")
    projects = gh_json(
        "project", "list", "--owner", ORG, "--format", "json", "--limit", "100"
    )
    match = next(
        (p for p in (projects or {}).get("projects", []) if p["title"] == title), None
    )
    if match:
        say(f"  found board #{match['number']}")
    else:
        match = gh_json(
            "project", "create", "--owner", ORG, "--title", title, "--format", "json"
        )
        say(f"  created board #{match['number']}")
    number, project_id = str(match["number"]), match["id"]

    fields = gh_json(
        "project", "field-list", number, "--owner", ORG, "--format", "json"
    )["fields"]
    by_name = {f["name"]: f for f in fields}

    # Status exists on every new board with Todo/In Progress/Done; extend it.
    status = by_name.get("Status")
    if status:
        have = [o["name"] for o in status.get("options", [])]
        if have != STATUS_OPTIONS:
            options = ",".join(
                f'{{name:"{n}",color:GRAY,description:""}}' for n in STATUS_OPTIONS
            )
            graphql(
                "mutation($f:ID!){updateProjectV2Field(input:{fieldId:$f,"
                f"singleSelectOptions:[{options}]}}){{projectV2Field{{... on "
                "ProjectV2SingleSelectField{id}}}}",
                f=status["id"],
            )
            say(f"  Status options set to: {', '.join(STATUS_OPTIONS)}")
        else:
            say("  Status options already correct")
    if "Priority" not in by_name:
        gh(
            "project",
            "field-create",
            number,
            "--owner",
            ORG,
            "--name",
            "Priority",
            "--data-type",
            "SINGLE_SELECT",
            "--single-select-options",
            ",".join(PRIORITY_OPTIONS),
        )
        say(f"  Priority field created: {', '.join(PRIORITY_OPTIONS)}")
    else:
        say("  Priority field exists")

    if repo:
        repo_id = gh_json("api", f"/repos/{repo}")["node_id"]
        graphql(
            "mutation($p:ID!,$r:ID!){linkProjectV2ToRepository(input:{projectId:$p,"
            "repositoryId:$r}){repository{id}}}",
            p=project_id,
            r=repo_id,
        )
        say(f"  linked {repo} to the board")
    url = f"https://github.com/orgs/{ORG}/projects/{number}"
    say(f"  board: {url}")
    return {"number": int(number), "id": project_id, "url": url, "title": title}


# ── main ──────────────────────────────────────────────────────────────────────


def main() -> int:
    say(f"ATC GitHub setup for organisation '{ORG}'  (set ATC_SETUP_ORG to change)")
    who = gh("api", "user", "--jq", ".login", check=False)
    if who.returncode != 0:
        say("gh is not signed in; run `gh auth login` first")
        return 1
    say(f"gh signed in as {who.stdout.strip()}")

    step_files()
    for role, prefix, slug, pem, oauth in APPS:
        if yes(f"\nConfigure {slug}?"):
            step_app(role, prefix, slug, pem, oauth)
    repo = step_repo()
    installs = step_installs(repo)
    board = step_board(repo)

    head("Summary")
    for _, prefix, default_slug, pem, oauth in APPS:
        slug = env_get(f"{prefix}_APP_SLUG") or default_slug
        bits = [
            f"id={'set' if env_get(f'{prefix}_APP_ID') else 'MISSING'}",
            f"webhook_secret={'set' if env_get(f'{prefix}_WEBHOOK_SECRET') else 'MISSING'}",
            f"key={'present' if (KEYS / pem).exists() else 'MISSING'}",
            f"installed={'yes' if slug in installs else 'no'}",
        ]
        if oauth:
            bits.append(
                f"client={'set' if env_get(f'{prefix}_CLIENT_SECRET') else 'MISSING'}"
            )
        say(f"  {slug}: " + ", ".join(bits))
    record = {"org": ORG, "repo": repo, "installations": installs, "board": board}
    ALPHA.write_text(json.dumps(record, indent=2) + "\n")
    say(f"  alpha record → {ALPHA.relative_to(ROOT)} (gitignored)")
    say("\nNever commit deploy/.env, deploy/keys/ or deploy/alpha.local.json.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        say("\naborted; re-run to continue where you left off")
        sys.exit(130)
