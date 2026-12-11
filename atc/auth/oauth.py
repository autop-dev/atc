"""Sign in with GitHub through the ATC App's user authorization (FR-001).

`GET /auth/github/start` → GitHub → `GET /auth/github/callback` → console.

* The state nonce is random, stored hashed in PostgreSQL with a 10-minute
  expiry, consumed by a single DELETE, *and* bound to the browser that started
  the flow by an HttpOnly cookie holding the same value. The cookie binding is
  what stops login CSRF: a victim who follows an attacker's callback link does
  not carry the attacker's nonce cookie.
* The code is exchanged server-side. The user token is used for exactly two
  reads (`/user`, `/user/memberships/orgs`), then revoked and dropped; it is never
  stored, logged, or returned (FR-001).
* While `ATC_SIGNUP_ALLOWLIST` is set (D99), a GitHub user with no tenant
  whose login is not listed gets no tenant, workspace, or session: they are
  recorded on the waitlist and sent to `/signin?waitlist=1`. Existing approved
  tenants are never locked out by the list; Pending tenants remain waitlisted.
* Every failure redirects to the console's sign-in page with a short error
  code, or answers 4xx/5xx with a fixed non-secret message (FR-008).
"""

from __future__ import annotations

import logging
import urllib.parse

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from atc.auth import sessions
from atc.db import StateStoreError
from atc.github.client import GitHubError
from atc.services import Services
from atc.store import intake

log = logging.getLogger("atc.auth")
router = APIRouter()


def _svc(request: Request) -> Services:
    return request.app.state.services


def _to_console(svc: Services, path: str) -> RedirectResponse:
    return RedirectResponse(f"{svc.settings.web_origin}{path}", status_code=303)


def _delete_oauth_cookie(response: Response, svc: Services) -> None:
    response.delete_cookie(
        sessions.oauth_cookie_name(svc.settings),
        **sessions.delete_cookie_kwargs(svc.settings),
    )


def _fail(svc: Services, code: str) -> RedirectResponse:
    # The console bounces a still-signed-in browser off /signin, so this line
    # is the only durable trace of why a sign-in did not complete.
    log.info("sign-in failed: %s", code)
    response = _to_console(svc, f"/signin?error={code}")
    _delete_oauth_cookie(response, svc)
    return response


@router.get("/auth/github/start")
def start(request: Request, return_to: str | None = None) -> Response:
    svc = _svc(request)
    if not svc.settings.oauth_client_id or not svc.settings.oauth_client_secret:
        return JSONResponse({"detail": "sign-in is not configured"}, status_code=503)
    nonce = sessions.new_token()
    svc.identity.create_oauth_state(
        sessions.token_hash(nonce),
        sessions.safe_return_path(return_to),
        sessions.OAUTH_STATE_TTL,
    )
    query = urllib.parse.urlencode(
        {
            "client_id": svc.settings.oauth_client_id,
            "redirect_uri": f"{svc.settings.public_url}/auth/github/callback",
            "state": nonce,
        }
    )
    response = RedirectResponse(
        f"{svc.settings.github_web_url}/login/oauth/authorize?{query}", status_code=302
    )
    response.set_cookie(
        sessions.oauth_cookie_name(svc.settings),
        nonce,
        **sessions.cookie_kwargs(svc.settings, sessions.OAUTH_STATE_TTL),
    )
    return response


def _exchange(svc: Services, code: str) -> str:
    body = svc.github.request(
        "POST",
        f"{svc.settings.github_web_url}/login/oauth/access_token",
        what="POST /login/oauth/access_token",
        data={
            "client_id": svc.settings.oauth_client_id,
            "client_secret": svc.settings.oauth_client_secret,
            "code": code,
            "redirect_uri": f"{svc.settings.public_url}/auth/github/callback",
        },
        accept="application/json",
    ).json()
    token = body.get("access_token")
    if not token:
        # GitHub answers 200 with {"error": "bad_verification_code"} etc.
        raise GitHubError(200, "OAuth code exchange")
    return token


def _revoke(svc: Services, token: str) -> None:
    try:
        svc.github.request(
            "DELETE",
            f"/applications/{svc.settings.oauth_client_id}/token",
            what="DELETE /applications/{client_id}/token",
            json={"access_token": token},
            auth=(
                svc.settings.oauth_client_id or "",
                svc.settings.oauth_client_secret or "",
            ),
            ok=(204, 404),
        )
    except GitHubError as exc:  # best effort; the token expires on its own
        log.warning("user token revocation failed: %s", exc)


def _may_register(svc: Services, github_user_id: int, login: str) -> bool:
    tenant = svc.identity.tenant_by_github_user(github_user_id)
    if tenant is not None and tenant.access_level == "pending":
        return False
    allowlist = svc.settings.signup_allowlist
    if allowlist is None or login.lower() in allowlist:
        return True
    return tenant is not None


def _waitlisted(svc: Services, user: dict) -> RedirectResponse:
    svc.identity.waitlist(
        github_user_id=int(user["id"]),
        login=user["login"],
        name=user.get("name"),
        avatar_url=user.get("avatar_url"),
    )
    svc.identity.audit("waitlisted", detail={"login": user["login"]})
    log.info("sign-in waitlisted: %s", user["login"])
    # The login is public and lets the console say which GitHub account
    # was used: the usual cause is a browser signed in to another one.
    query = urllib.parse.urlencode({"waitlist": "1", "login": user["login"]})
    response = _to_console(svc, f"/signin?{query}")
    _delete_oauth_cookie(response, svc)
    return response


@router.get("/auth/github/callback")
def callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> Response:
    svc = _svc(request)
    if error:
        return _fail(svc, "denied")
    cookie = request.cookies.get(sessions.oauth_cookie_name(svc.settings))
    if not code or not state or not cookie or cookie != state:
        return _fail(svc, "state")
    try:
        return_to = svc.identity.consume_oauth_state(sessions.token_hash(state))
    except StateStoreError:
        return _fail(svc, "unavailable")
    if return_to is None:
        return _fail(svc, "state")

    try:
        user_token = _exchange(svc, code)
    except GitHubError:
        return _fail(svc, "github")
    try:
        user = svc.github.request(
            "GET", "/user", what="GET /user", bearer=user_token
        ).json()
        memberships = svc.github.paginate_list(
            "/user/memberships/orgs",
            bearer=user_token,
            what="GET /user/memberships/orgs",
            params={"state": "active"},
        )
    except GitHubError:
        return _fail(svc, "github")
    finally:
        _revoke(svc, user_token)
        del user_token

    try:
        may_register = _may_register(svc, int(user["id"]), user["login"])
        if may_register:
            tenant, workspace = svc.identity.upsert_tenant(
                github_user_id=int(user["id"]),
                login=user["login"],
                name=user.get("name"),
                avatar_url=user.get("avatar_url"),
            )
        if not may_register or tenant.access_level == "pending":
            return _waitlisted(svc, user)
        # Memberships identify owned organisations before any App is installed.
        # Only public account ids survive on the session; membership roles are
        # checked again through the ATC App when the organisation is linked.
        accounts = {
            int(org["id"]): {**org, "type": "Organization"}
            for membership in memberships
            if membership.get("state") == "active"
            and membership.get("role") == "admin"
            and (org := membership.get("organization") or {}).get("id")
            and org.get("login")
        }
        with svc.database().transaction() as conn:
            for account in accounts.values():
                intake.upsert_account(conn, account)
        candidates = sorted(accounts)
        token = sessions.new_token()
        if not svc.identity.create_session(
            sessions.token_hash(token),
            tenant.id,
            svc.settings.session_ttl_seconds,
            candidates,
        ):
            return _waitlisted(svc, user)
        svc.identity.audit(
            "sign_in",
            tenant_id=tenant.id,
            workspace_id=workspace.id,
            detail={"org_candidates": len(candidates)},
        )
    except StateStoreError:
        return _fail(svc, "unavailable")

    response = _to_console(svc, return_to)
    _delete_oauth_cookie(response, svc)
    response.set_cookie(
        sessions.session_cookie_name(svc.settings),
        token,
        **sessions.cookie_kwargs(svc.settings, svc.settings.session_ttl_seconds),
    )
    return response
