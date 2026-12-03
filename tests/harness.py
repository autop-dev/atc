"""API test harness: an app wired to the fake GitHub and the test database.

Every secret the plane holds is set to a recognisable *canary* value so the
canary suite can assert none of them ever appears in a response, a redirect,
a cookie other than the session's own, or a log line (SC-004).
"""

from __future__ import annotations

import hashlib
import hmac
import itertools
import json
import urllib.parse
from collections.abc import Mapping
from typing import Any

from fastapi.testclient import TestClient

from atc.app import create_app
from atc.db import Database
from atc.protocol import PROTOCOL_MAX
from atc.settings import Settings
from tests.conftest import SHARD
from tests.fakegithub import (
    API,
    APP_IDS,
    INDEX,
    PRIVATE_KEYS,
    SIGNING_KEYS,
    WEB,
    FakeGitHub,
)

PUBLIC = "https://api.example.test"
CONSOLE = "https://app.example.test"
CANARIES = {
    "ATC_SESSION_SECRET": "CANARY-session-secret-7f1c",
    "ATC_WEBHOOK_SECRET": "CANARY-atc-webhook-2b9e",
    "ATC_CODER_WEBHOOK_SECRET": "CANARY-coder-webhook-5d0a",
    "ATC_REVIEWER_WEBHOOK_SECRET": "CANARY-reviewer-webhook-8e3f",
    "ATC_CLIENT_SECRET": "CANARY-oauth-client-secret-4a6b",
}
WEBHOOK_SECRETS = {
    "atc": CANARIES["ATC_WEBHOOK_SECRET"],
    "coder": CANARIES["ATC_CODER_WEBHOOK_SECRET"],
    "reviewer": CANARIES["ATC_REVIEWER_WEBHOOK_SECRET"],
}
# The real autop-coder[bot] account's user id (public): the default author.
CODER_BOT_USER_ID = "334160847"
_deliveries = itertools.count(1)


def settings(database_url: str | None) -> Settings:
    env = {
        "ATC_PUBLIC_URL": PUBLIC,
        "ATC_WEB_ORIGIN": CONSOLE,
        "ATC_GITHUB_API_URL": API,
        "ATC_GITHUB_WEB_URL": WEB,
        "ATC_CLIENT_ID": "Iv1.test-client",
        "ATC_RUNNER_INDEX_URL": INDEX,
        **CANARIES,
    }
    for app, prefix in (
        ("atc", "ATC_"),
        ("coder", "ATC_CODER_"),
        ("reviewer", "ATC_REVIEWER_"),
    ):
        env[f"{prefix}APP_ID"] = APP_IDS[app]
        env[f"{prefix}PRIVATE_KEY_PATH"] = f"/nonexistent/{app}.pem"  # keys injected
    env["ATC_CODER_BOT_USER_ID"] = CODER_BOT_USER_ID
    if database_url:
        env["ATC_DATABASE_URL"] = database_url
    return Settings.from_env(env)


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def plane_keys(shard: tuple[int, int] | None) -> Mapping[str, Any]:
    """The keys a harness plane signs with: loaded key objects in CI's shards,
    where they cut the step under SC-002 (S043-7); PEM text everywhere else,
    so the local gate's wall clock stays as it was (SC-005)."""
    return PRIVATE_KEYS if shard is None else SIGNING_KEYS


class Harness:
    def __init__(
        self,
        db: Database,
        fake: FakeGitHub,
        database_url: str,
        *,
        private_keys: Mapping[str, Any] | None = None,
    ):
        self.db = db
        self.fake = fake
        self.app = create_app(
            settings(database_url),
            db=db,
            github_transport=fake.transport(),
            private_keys=plane_keys(SHARD) if private_keys is None else private_keys,
        )
        self.anon = self.client()

    def client(self) -> TestClient:
        return TestClient(self.app, base_url=PUBLIC, follow_redirects=False)

    # ── webhooks ─────────────────────────────────────────────────────────────

    def webhook(
        self,
        app: str,
        event: str,
        payload: dict[str, Any],
        *,
        delivery: str | None = None,
        secret: str | None = None,
    ):
        body = json.dumps(payload).encode()
        return self.anon.post(
            f"/webhooks/github/{app}",
            content=body,
            headers={
                "X-GitHub-Event": event,
                "X-GitHub-Delivery": delivery or f"delivery-{next(_deliveries)}",
                "X-Hub-Signature-256": sign(secret or WEBHOOK_SECRETS[app], body),
                "Content-Type": "application/json",
            },
        )

    def install(
        self,
        app: str,
        installation_id: int,
        account: dict[str, Any],
        repos: list[dict[str, Any]],
        *,
        sender: dict[str, Any] | None = None,
        permissions: dict[str, str] | None = None,
    ):
        """Install an App on GitHub (fake) and deliver the signed webhook."""
        inst = self.fake.add_installation(installation_id, app, account, repos)
        inst.permissions = permissions or {"metadata": "read"}
        return self.webhook(
            app,
            "installation",
            {
                "action": "created",
                "installation": {
                    "id": installation_id,
                    "account": account,
                    "repository_selection": "selected",
                    "permissions": inst.permissions,
                    "events": [],
                },
                "repositories": [
                    {"id": r["id"], "full_name": r["full_name"]} for r in repos
                ],
                "sender": sender or {"id": 1, "login": "someone"},
            },
        )

    def install_all(self, base_id: int, account: dict, repos: list[dict], sender=None):
        for offset, app in enumerate(("atc", "coder", "reviewer")):
            r = self.install(app, base_id + offset, account, repos, sender=sender)
            assert r.status_code == 200, r.text

    # ── sign-in ──────────────────────────────────────────────────────────────

    def sign_in(self, login: str, *, link_orgs: bool = True) -> SignedIn:
        client = self.client()
        start = client.get("/auth/github/start", params={"return_to": "/projects"})
        assert start.status_code == 302, start.text
        state = urllib.parse.parse_qs(
            urllib.parse.urlparse(start.headers["location"]).query
        )["state"][0]
        code = self.fake.issue_code(login)
        done = client.get(
            "/auth/github/callback", params={"code": code, "state": state}
        )
        assert done.status_code == 303, done.text
        assert done.headers["location"] == f"{CONSOLE}/projects"
        me = client.get("/api/v1/me").json()
        who = SignedIn(client, me)
        # Most flow tests start with a connected project. Exercise the same
        # explicit API choice the console makes; auth tests opt out to inspect
        # the unlinked state and choose one organisation themselves.
        if link_orgs:
            candidates = who.get(who.ws("/org-candidates")).json()
            for candidate in candidates:
                if candidate["role"] == "admin" and not candidate["linked"]:
                    linked = who.post(who.ws(f"/orgs/{candidate['id']}/link"))
                    assert linked.status_code == 201, linked.text
        return who


class SignedIn:
    """A browser session: cookie jar + CSRF token + trusted Origin."""

    def __init__(self, client: TestClient, me: dict[str, Any]):
        self.client = client
        self.me = me
        self.csrf = me["csrf_token"]
        self.workspace_id = me["workspaces"][0]["id"]

    @property
    def headers(self) -> dict[str, str]:
        return {"Origin": CONSOLE, "X-CSRF-Token": self.csrf}

    def ws(self, path: str = "") -> str:
        return f"/api/v1/workspaces/{self.workspace_id}{path}"

    def get(self, path: str, **kw):
        return self.client.get(path, **kw)

    def post(self, path: str, **kw):
        return self.client.post(path, headers=self.headers, **kw)

    def patch(self, path: str, **kw):
        return self.client.patch(path, headers=self.headers, **kw)

    def delete(self, path: str, **kw):
        return self.client.request("DELETE", path, headers=self.headers, **kw)


class RunnerClient:
    """A runner talking /api/runner/v1 with a bearer token."""

    def __init__(self, harness: Harness, token: str):
        self.http = harness.client()
        self.token = token

    def post(
        self, path: str, body: dict[str, Any] | None = None, token: str | None = None
    ):
        return self.http.post(
            f"/api/runner/v1{path}",
            json=body or {},
            headers={"Authorization": f"Bearer {token or self.token}"},
        )

    def get(self, path: str, token: str | None = None):
        return self.http.get(
            f"/api/runner/v1{path}",
            headers={"Authorization": f"Bearer {token or self.token}"},
        )

    def register(self, **over: Any):
        body = {
            "protocol_min": 1,
            "protocol_max": PROTOCOL_MAX,
            "build_tag": "autop-runner/test",
            "os": "darwin",
            "arch": "arm64",
            "max_concurrent_jobs": 1,
            "repos_ready": [],
            "runtimes_ready": ["claude"],
        } | over
        r = self.post("/register", body)
        if r.status_code == 200 and "credential" in r.json():
            self.token = r.json()["credential"]
        return r

    def claim(self, **over: Any):
        return self.post(
            "/claim",
            {"protocol_min": 1, "protocol_max": PROTOCOL_MAX, "wait_seconds": 0} | over,
        )

    def lease(self, job: dict[str, Any], path: str, **extra: Any):
        body = {"attempt_id": job["attempt_id"], "epoch": job["epoch"]} | extra
        return self.post(f"/jobs/{job['job_id']}/{path}", body)
