"""GitHub sign-in, sessions, CSRF and Origin (US1 scenarios 1 and 6, SC-005)."""

from __future__ import annotations

import concurrent.futures
import dataclasses
import logging
import urllib.parse

import pytest

from atc.store import IdentityStore
from tests.conftest import requires_db
from tests.harness import CONSOLE

pytestmark = requires_db

ORG = {"id": 700, "login": "acme", "type": "Organization"}
REPO = {"id": 7001, "full_name": "acme/api", "private": True}


def _state(start) -> str:
    return urllib.parse.parse_qs(
        urllib.parse.urlparse(start.headers["location"]).query
    )["state"][0]


def _count(db, table: str) -> int:
    with db.transaction() as conn:
        return conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]


def _cookie_header(response, name: str) -> str:
    return next(
        header.lower()
        for header in response.headers.get_list("set-cookie")
        if header.startswith(f"{name}=")
    )


def _assert_hardened_deletion(header: str, *, secure: bool) -> None:
    for attribute in ("httponly", "samesite=lax", "path=/", "max-age=0"):
        assert attribute in header
    assert ("secure" in header) is secure


def test_sign_in_creates_tenant_workspace_and_a_hardened_session(api):
    api.fake.add_user("alice", 42)
    client = api.client()
    start = client.get("/auth/github/start")
    assert start.headers["location"].startswith(
        "https://github.test/login/oauth/authorize?"
    )
    query = urllib.parse.parse_qs(
        urllib.parse.urlparse(start.headers["location"]).query
    )
    assert query["redirect_uri"] == ["https://api.example.test/auth/github/callback"]

    done = client.get(
        "/auth/github/callback",
        params={"code": api.fake.issue_code("alice"), "state": query["state"][0]},
    )
    assert done.status_code == 303
    cookie = next(
        c
        for c in done.headers.get_list("set-cookie")
        if c.startswith("__Host-atc_session=")
    )
    lowered = cookie.lower()
    for flag in ("httponly", "secure", "samesite=lax", "path=/"):
        assert flag in lowered
    assert "domain=" not in lowered  # host-only

    me = client.get("/api/v1/me").json()
    assert me["tenant"]["login"] == "alice"
    assert [w["name"] for w in me["workspaces"]] == ["alice"]
    # The user token was revoked and never stored.
    assert len(api.fake.revoked) == 1
    with api.db.transaction() as conn:
        dump = str(conn.execute("SELECT * FROM sessions").fetchall())
        dump += str(conn.execute("SELECT * FROM tenants").fetchall())
    assert api.fake.revoked[0] not in dump


def test_second_sign_in_reuses_the_tenant_and_workspace(api):
    api.fake.add_user("alice", 42)
    a = api.sign_in("alice")
    b = api.sign_in("alice")
    assert a.me["tenant"]["id"] == b.me["tenant"]["id"]
    assert a.workspace_id == b.workspace_id
    assert _count(api.db, "sessions") == 2


def test_concurrent_first_sign_ins_converge_on_one_workspace(db):
    identity = IdentityStore(db)

    def upsert(_):
        return identity.upsert_tenant(github_user_id=99, login="racer")

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(upsert, range(32)))
    assert len({t.id for t, _ in results}) == 1
    assert len({w.id for _, w in results}) == 1
    assert _count(db, "workspaces") == 1


@pytest.mark.parametrize("case", ["no_cookie", "forged", "replayed", "expired"])
def test_bad_state_fails_closed(api, case):
    api.fake.add_user("alice", 42)
    client = api.client()
    state = _state(client.get("/auth/github/start"))
    params = {"code": api.fake.issue_code("alice"), "state": state}
    if case == "no_cookie":
        client = api.client()  # a victim's browser following the link
    elif case == "forged":
        params["state"] = "forged"
    elif case == "replayed":
        ok = client.get("/auth/github/callback", params=params)
        assert ok.status_code == 303
        client.cookies.set("__Host-atc_oauth", state)
        params["code"] = api.fake.issue_code("alice")
    elif case == "expired":
        api.db.execute(
            "UPDATE oauth_states SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1s'"
        )
    r = client.get("/auth/github/callback", params=params)
    assert r.status_code == 303
    assert r.headers["location"] == f"{CONSOLE}/signin?error=state"
    expected_sessions = 1 if case == "replayed" else 0
    assert _count(api.db, "sessions") == expected_sessions


def test_denied_bad_code_and_outage(api, caplog):
    caplog.set_level(logging.INFO, logger="atc.auth")
    api.fake.add_user("alice", 42)
    client = api.client()
    r = client.get("/auth/github/callback", params={"error": "access_denied"})
    assert r.headers["location"] == f"{CONSOLE}/signin?error=denied"

    state = _state(client.get("/auth/github/start"))
    r = client.get("/auth/github/callback", params={"code": "bogus", "state": state})
    assert r.headers["location"] == f"{CONSOLE}/signin?error=github"

    state = _state(client.get("/auth/github/start"))
    code = api.fake.issue_code("alice")
    api.fake.down = True
    r = client.get("/auth/github/callback", params={"code": code, "state": state})
    assert r.headers["location"] == f"{CONSOLE}/signin?error=github"
    assert _count(api.db, "tenants") == 0
    # The console hides /signin from a still-signed-in browser: the reason
    # survives only in the log, as a code with no token or user data.
    assert [
        r.getMessage() for r in caplog.records if r.getMessage().startswith("sign-in")
    ] == ["sign-in failed: denied", "sign-in failed: github", "sign-in failed: github"]


@pytest.mark.parametrize(
    ("return_to", "expected"),
    [
        ("/projects/x", "/projects/x"),
        ("//evil.example", "/"),
        ("https://evil.example", "/"),
        ("/\\evil", "/"),
    ],
)
def test_return_to_cannot_open_redirect(api, return_to, expected):
    api.fake.add_user("alice", 42)
    client = api.client()
    state = _state(client.get("/auth/github/start", params={"return_to": return_to}))
    r = client.get(
        "/auth/github/callback",
        params={"code": api.fake.issue_code("alice"), "state": state},
    )
    assert r.headers["location"] == f"{CONSOLE}{expected}"


def test_protected_routes_need_a_live_session(api):
    assert api.anon.get("/api/v1/me").status_code == 401
    api.fake.add_user("alice", 42)
    alice = api.sign_in("alice", link_orgs=False)
    api.db.execute("UPDATE sessions SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1s'")
    r = alice.get("/api/v1/me")
    assert r.status_code == 401
    assert r.json() == {"detail": "not signed in"}


def test_logout_revokes_the_session(api):
    api.fake.add_user("alice", 42)
    alice = api.sign_in("alice", link_orgs=False)
    assert alice.post("/api/v1/session/logout").status_code == 204
    alice.client.cookies.clear()
    # Even replaying the old cookie does not work.
    assert alice.get("/api/v1/me").status_code == 401


def test_logout_deletes_host_cookie_with_secure_attributes(api):
    api.fake.add_user("alice", 42)
    alice = api.sign_in("alice", link_orgs=False)

    response = alice.post("/api/v1/session/logout")

    assert response.status_code == 204
    header = _cookie_header(response, "__Host-atc_session")
    _assert_hardened_deletion(header, secure=True)


def test_oauth_cookie_deletion_matches_set(api):
    api.fake.add_user("alice", 42)
    client = api.client()
    start = client.get("/auth/github/start")
    state = _state(start)

    done = client.get(
        "/auth/github/callback",
        params={"code": api.fake.issue_code("alice"), "state": state},
    )

    set_header = _cookie_header(start, "__Host-atc_oauth")
    delete_header = _cookie_header(done, "__Host-atc_oauth")
    for attribute in ("httponly", "secure", "samesite=lax", "path=/"):
        assert attribute in set_header
        assert attribute in delete_header
    assert "max-age=0" in delete_header


def test_local_http_deletion_omits_secure(api):
    svc = api.app.state.services
    svc.settings = dataclasses.replace(svc.settings, public_url="http://127.0.0.1:8000")
    api.fake.add_user("alice", 42)
    alice = api.sign_in("alice", link_orgs=False)

    response = alice.post("/api/v1/session/logout")

    assert response.status_code == 204
    header = _cookie_header(response, "atc_session")
    _assert_hardened_deletion(header, secure=False)


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-CSRF-Token": "wrong"},
        {"Origin": "https://evil.example"},  # right token, wrong origin (filled below)
        {"Origin": CONSOLE},  # right origin, no token
        {"Origin": CONSOLE, "X-CSRF-Token": "wrong"},
    ],
)
def test_denied_mutations_change_nothing(api, headers):
    """SC-005: every CSRF/Origin failure is a 403 with zero state change."""
    api.fake.add_user("alice", 42)
    alice = api.sign_in("alice", link_orgs=False)
    if headers.get("Origin") == "https://evil.example":
        headers = {**headers, "X-CSRF-Token": alice.csrf}
    with api.db.transaction() as conn:
        before = conn.execute("SELECT * FROM sessions").fetchall()
        before += conn.execute("SELECT * FROM workspaces").fetchall()
    r = alice.client.patch(alice.ws(), json={"name": "pwned"}, headers=headers)
    assert r.status_code == 403
    r = alice.client.post("/api/v1/session/logout", headers=headers)
    assert r.status_code == 403
    with api.db.transaction() as conn:
        after = conn.execute("SELECT * FROM sessions").fetchall()
        after += conn.execute("SELECT * FROM workspaces").fetchall()
    assert before == after


def test_csrf_token_is_bound_to_the_session(api):
    api.fake.add_user("alice", 42)
    api.fake.add_user("bob", 43)
    alice, bob = api.sign_in("alice"), api.sign_in("bob")
    r = alice.client.patch(
        alice.ws(),
        json={"name": "x"},
        headers={"Origin": CONSOLE, "X-CSRF-Token": bob.csrf},
    )
    assert r.status_code == 403
    assert alice.patch(alice.ws(), json={"name": "Alice's"}).json()["name"] == "Alice's"


def test_console_asks_which_org_to_link_and_rechecks_owner(api):
    """Every visible org is offered, but only a chosen, owned one is linked."""
    api.fake.add_user("alice", 42)
    other = {"id": 701, "login": "other", "type": "Organization"}
    api.install_all(7100, ORG, [REPO])
    api.install_all(7200, other, [{"id": 7011, "full_name": "other/x"}])
    api.fake.set_role("acme", "alice", "admin")
    api.fake.set_role("other", "alice", "admin")
    alice = api.sign_in("alice", link_orgs=False)
    assert alice.get(alice.ws("/orgs")).json() == []
    choices = alice.get(alice.ws("/org-candidates")).json()
    assert [(o["login"], o["role"], o["linked"]) for o in choices] == [
        ("acme", "admin", False),
        ("other", "admin", False),
    ]
    assert alice.post(alice.ws("/orgs/701/link")).status_code == 201
    orgs = alice.get(alice.ws("/orgs")).json()
    assert [o["login"] for o in orgs] == ["other"]
    assert orgs[0]["role"] == "admin"
    assert {k: v["status"] for k, v in orgs[0]["installations"].items()} == {
        "atc": "active",
        "coder": "active",
        "reviewer": "active",
    }


def test_non_owner_cannot_link_even_when_the_app_is_visible(api):
    api.fake.add_user("alice", 42)
    api.install_all(7100, ORG, [REPO])
    api.fake.set_role("acme", "alice", "member")
    alice = api.sign_in("alice", link_orgs=False)
    assert alice.get(alice.ws("/org-candidates")).json() == []
    denied = alice.post(alice.ws("/orgs/700/link"))
    assert denied.status_code == 404
    assert alice.get(alice.ws("/orgs")).json() == []
    api.fake.set_role("acme", "alice", "admin")
    refreshed = api.sign_in("alice", link_orgs=False)
    assert refreshed.post(refreshed.ws("/orgs/700/link")).status_code == 201


def test_owned_org_is_offered_before_installation_and_link_recovers_missed_webhooks(
    api,
):
    api.fake.add_user("alice", 42)
    api.fake.add_org(ORG)
    api.fake.set_role("acme", "alice", "admin")

    alice = api.sign_in("alice", link_orgs=False)
    assert alice.get(alice.ws("/org-candidates")).json() == [
        {"id": 700, "login": "acme", "role": "admin", "linked": False}
    ]
    assert alice.get(alice.ws("/org-candidates/700/installations")).json() == {
        "atc": None,
        "coder": None,
        "reviewer": None,
    }
    assert alice.post(alice.ws("/orgs/700/link")).status_code == 422
    for offset, app in enumerate(("atc", "coder", "reviewer")):
        api.fake.add_installation(7100 + offset, app, ORG, [REPO])
    status = alice.get(alice.ws("/org-candidates/700/installations")).json()
    assert {app: item["status"] for app, item in status.items()} == {
        "atc": "active",
        "coder": "active",
        "reviewer": "active",
    }
    api.fake.installations[7102].suspended = True
    assert (
        alice.get(alice.ws("/org-candidates/700/installations")).json()["reviewer"][
            "status"
        ]
        == "suspended"
    )
    assert alice.post(alice.ws("/orgs/700/link")).status_code == 422
    api.fake.installations[7102].suspended = False
    assert alice.post(alice.ws("/orgs/700/link")).status_code == 201
    assert len(alice.get(alice.ws("/orgs")).json()) == 1


def test_lost_ownership_between_listing_and_link_is_rejected(api):
    api.fake.add_user("alice", 42)
    api.install_all(7100, ORG, [REPO])
    api.fake.set_role("acme", "alice", "admin")
    alice = api.sign_in("alice", link_orgs=False)
    assert alice.get(alice.ws("/org-candidates")).json()[0]["role"] == "admin"
    api.fake.set_role("acme", "alice", "member")
    assert alice.post(alice.ws("/orgs/700/link")).status_code == 422
    assert alice.get(alice.ws("/orgs")).json() == []


def test_link_refuses_org_not_seen_in_this_session(api):
    api.fake.add_user("alice", 42)
    alice = api.sign_in("alice")
    api.install_all(7100, ORG, [REPO])
    api.fake.set_role("acme", "alice", "admin")
    assert alice.post(alice.ws("/orgs/700/link")).status_code == 404
    assert alice.get(alice.ws("/orgs")).json() == []
    refreshed = api.sign_in("alice", link_orgs=False)
    assert refreshed.post(refreshed.ws("/orgs/700/link")).status_code == 201


def test_installer_who_is_a_tenant_must_choose_the_org(api):
    """An installation webhook never bypasses console choice."""
    api.fake.add_user("alice", 42)
    alice = api.sign_in("alice")
    assert alice.get(alice.ws("/orgs")).json() == []
    api.fake.set_role("acme", "alice", "admin")
    api.install_all(7300, ORG, [REPO], sender={"id": 42, "login": "alice"})
    assert alice.get(alice.ws("/orgs")).json() == []


# ── signup allowlist and waitlist (D99) ──────────────────────────────────────


def _restrict(api, *logins: str) -> None:
    svc = api.app.state.services
    svc.settings = dataclasses.replace(svc.settings, signup_allowlist=frozenset(logins))


def _callback(api, login: str):
    client = api.client()
    state = _state(client.get("/auth/github/start"))
    code = api.fake.issue_code(login)
    return client, client.get(
        "/auth/github/callback", params={"code": code, "state": state}
    )


def _waitlist(db) -> list[dict]:
    with db.transaction() as conn:
        return conn.execute(
            "SELECT github_user_id, login, attempts FROM waitlist ORDER BY login"
        ).fetchall()


def test_allowlisted_login_registers_case_insensitively(api):
    _restrict(api, "alice")
    api.fake.add_user("Alice", 42)
    alice = api.sign_in("Alice")
    assert alice.me["tenant"]["login"] == "Alice"
    assert _waitlist(api.db) == []


def test_unlisted_login_is_waitlisted_without_a_tenant_or_session(api, caplog):
    caplog.set_level(logging.INFO, logger="atc.auth")
    _restrict(api, "alice")
    api.fake.add_user("mallory", 66)
    client, r = _callback(api, "mallory")
    assert r.status_code == 303
    assert r.headers["location"] == f"{CONSOLE}/signin?waitlist=1&login=mallory"
    assert not any(
        c.startswith("__Host-atc_session=") for c in r.headers.get_list("set-cookie")
    )
    assert client.get("/api/v1/me").status_code == 401
    assert _count(api.db, "tenants") == 0
    assert _count(api.db, "sessions") == 0
    # The user token was still revoked.
    assert len(api.fake.revoked) == 1
    assert "sign-in waitlisted: mallory" in [r.getMessage() for r in caplog.records]

    _callback(api, "mallory")
    assert _waitlist(api.db) == [
        {"github_user_id": 66, "login": "mallory", "attempts": 2}
    ]


def test_existing_tenants_keep_signing_in_after_the_list_closes(api):
    api.fake.add_user("alice", 42)
    api.sign_in("alice")
    _restrict(api)  # present but empty: nobody new
    again = api.sign_in("alice")
    assert again.me["tenant"]["login"] == "alice"
    assert _waitlist(api.db) == []


def test_approving_a_waitlisted_user_lets_them_register_and_clears_the_row(api):
    _restrict(api)
    api.fake.add_user("bob", 77)
    _callback(api, "bob")
    assert [w["login"] for w in _waitlist(api.db)] == ["bob"]
    _restrict(api, "bob")
    assert api.sign_in("bob").me["tenant"]["login"] == "bob"
    assert _waitlist(api.db) == []


def test_open_signup_when_the_allowlist_is_unset(api):
    assert api.app.state.services.settings.signup_allowlist is None
    api.fake.add_user("anyone", 5)
    assert api.sign_in("anyone").me["tenant"]["login"] == "anyone"
