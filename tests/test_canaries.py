"""Secret canaries (SC-004): drive every phase-1 path — sign-in success and
failure, webhooks good and bad, project rules, cross-tenant probes, GitHub
outage, readiness — and assert that no secret the plane holds, and no token
it handled, appears in any response body, header, redirect, or log record."""

from __future__ import annotations

import logging

import pytest

from atc import actions
from atc.api import v1_console
from atc.flows import audit
from atc.logconfig import JsonFormatter
from tests import harness
from tests.conftest import requires_db
from tests.fakegithub import PRIVATE_KEYS

pytestmark = requires_db


@pytest.fixture
def api(db, fake, migrated_url):
    """The plane holding its keys as PEM text, as deployed, so the key
    material below is a canary it really holds."""
    return harness.Harness(db, fake, migrated_url, private_keys=PRIVATE_KEYS)


ORG = {"id": 900, "login": "acme", "type": "Organization"}
USER = {"id": 901, "login": "solo", "type": "User"}
REPO = {"id": 9001, "full_name": "acme/api", "private": True}


def test_no_secret_or_token_escapes(api, caplog):
    caplog.set_level(logging.DEBUG)
    seen: list[str] = []

    def keep(r):
        seen.append(r.text)
        seen.extend(f"{k}: {v}" for k, v in r.headers.items() if k != "set-cookie")
        return r

    fake = api.fake
    fake.add_user("alice", 42)
    fake.add_user("mallory", 66)
    fake.set_role("acme", "alice", "admin")
    fake.add_board("acme", 1, "PVT_1")

    keep(api.webhook("atc", "installation", {"action": "created"}, secret="wrong"))
    for i, app in enumerate(("atc", "coder", "reviewer")):
        keep(api.install(app, 9100 + i, ORG, [REPO]))
    keep(api.install("atc", 9200, USER, []))
    keep(api.webhook("atc", "issues", {"action": "opened"}))

    alice = api.sign_in("alice")
    mallory = api.sign_in("mallory")
    client = api.client()
    keep(client.get("/auth/github/start"))
    keep(client.get("/auth/github/callback", params={"code": "x", "state": "y"}))
    keep(alice.get("/api/v1/me"))
    body = {
        "name": "A",
        "slug": "a",
        "org_id": 900,
        "board_number": 1,
        "control_repo_id": 9001,
        "repo_ids": [9001],
    }
    project = keep(alice.post(alice.ws("/projects"), json=body)).json()
    keep(alice.post(alice.ws("/projects"), json=body | {"config": {"api_key": "v"}}))
    # Phase 5 console reads: the board (read with an ATC installation token)
    # and a job's event page and stream.
    keep(alice.get(alice.ws(f"/projects/{project['id']}/board")))
    # Spec 044 US1: the setup facts (board, trees and labels as Autop ATC).
    keep(alice.get(alice.ws(f"/projects/{project['id']}/setup-facts")))
    noop = keep(
        alice.post(alice.ws(f"/projects/{project['id']}/jobs"), json={"kind": "noop"})
    ).json()
    keep(alice.post(alice.ws(f"/jobs/{noop['id']}/cancel")))
    keep(alice.get(alice.ws(f"/jobs/{noop['id']}/events")))
    keep(alice.get(alice.ws(f"/jobs/{noop['id']}/events/stream")))
    # Spec 042 US11: every authoring route, including its refusals.
    chat = alice.ws(f"/projects/{project['id']}/authoring")
    sid = keep(alice.post(chat, json={})).json()["id"]
    keep(alice.get(chat))
    keep(alice.post(f"{chat}/{sid}/messages", json={"content": "Plan a page"}))
    keep(alice.post(f"{chat}/{sid}/messages", json={"content": ""}))
    keep(alice.get(f"{chat}/{sid}"))
    for verb in ("cancel", "retry", "close", "confirm", "discard"):
        keep(alice.post(f"{chat}/{sid}/{verb}"))
    keep(alice.client.post(f"{chat}/{sid}/close"))  # no CSRF
    keep(
        mallory.get(
            f"/api/v1/workspaces/{alice.workspace_id}/projects/"
            f"{project['id']}/authoring/{sid}"
        )
    )
    keep(
        mallory.get(f"/api/v1/workspaces/{alice.workspace_id}/projects/{project['id']}")
    )
    keep(alice.client.patch(alice.ws(), json={"name": "x"}))  # no CSRF
    fake.down = True
    api.app.state.services.apps["atc"].forget(9100)
    keep(alice.post(alice.ws("/orgs/900/verify")))
    v1_console._board_cache.clear()
    keep(alice.get(alice.ws(f"/projects/{project['id']}/board")))  # 502, no detail
    keep(alice.get(alice.ws(f"/projects/{project['id']}/setup-facts")))  # words only
    keep(
        api.webhook(
            "atc",
            "installation",
            {"action": "created", "installation": {"id": 9100, "account": ORG}},
        )
    )
    fake.down = False
    keep(api.anon.get("/readyz"))

    haystack = (
        "\n".join(seen)
        + "\n"
        + "\n".join(f"{r.getMessage()} {r.exc_text or ''}" for r in caplog.records)
        # What the deployed plane actually writes (atc.logconfig, phase 6).
        + "\n"
        + "\n".join(JsonFormatter().format(r) for r in caplog.records)
    )
    secrets = [*harness.CANARIES.values()]
    secrets += [pem.splitlines()[1] for pem in PRIVATE_KEYS.values()]  # key material
    secrets += list(fake.inst_tokens)  # every installation token minted
    secrets += fake.revoked  # every user token issued
    secrets.append(alice.client.cookies.get("__Host-atc_session"))
    assert fake.inst_tokens and fake.revoked  # the paths above really ran
    leaked = [s for s in secrets if s and s in haystack]
    assert leaked == []


def test_review_explanations_carry_no_secret(api, caplog):
    """Spec 011 (SC-004): every request explanation — restricted verdict,
    obligatory action, escalation, a standalone reason — holds only bounded,
    redacted reason/path/reviewer evidence."""
    from atc import actions
    from atc.github import issues
    from atc.store import actions as outbox
    from tests.world import APP, SHA, World

    caplog.set_level(logging.DEBUG)
    fake = api.fake
    fake.add_pull("acme/app", 21, sha=SHA, files=[".github/workflows/ci.yml"])
    fake.add_pull("acme/app", 22, sha=SHA)
    world = World(
        api,
        {
            "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
            "obligatory_reviewers": {"acme/app": ["@bob"]},
        },
    )
    job = world.job("pr_review", pr=21)
    block = {"repo": "acme/app", "pr": 21, "head_sha": SHA, "verdict": "APPROVE"}
    world.report(job, {"verdict": block | {"findings": "", "oversized": []}})
    with api.db.transaction() as conn:
        outbox.plan(
            conn,
            world.workspace_id,
            world.project,
            "canary",
            [
                outbox.Planned(
                    kind="reviewers",
                    dedup="c-reviewers",
                    repo_id=APP["id"],
                    number=22,
                    payload={"reviewers": ["bob"], "skip_epic_base": True},
                ),
                outbox.Planned(
                    kind="escalate",
                    dedup="c-escalate",
                    repo_id=APP["id"],
                    number=22,
                    payload={"entity": "pr", "policy_id": "p", "reason": "stuck"},
                ),
            ],
        )
    actions.run_due(api.app.state.services)
    svc = api.app.state.services
    leaked = "ghp_" + "Z" * 36
    issues.request_reviewers(
        svc.github,
        svc.apps["atc"].installation_token(8810).token,
        "acme/app",
        22,
        ["carol"],
        reason=issues.escalation_reason("q", f"runner said {leaked}"),
        author="autop-atc[bot]",
    )
    bodies = [c["body"] for key in fake.comments for c in fake.comments[key]]
    explained = [b for b in bodies if issues.REQUEST_PREFIX in b]
    assert len(explained) == 3 and "[redacted]" in explained[-1]
    haystack = "\n".join(bodies) + "\n".join(r.getMessage() for r in caplog.records)
    secrets = [*harness.CANARIES.values(), *fake.inst_tokens, leaked]
    secrets += [pem.splitlines()[1] for pem in PRIVATE_KEYS.values()]
    assert fake.inst_tokens
    assert [s for s in secrets if s in haystack] == []


def test_audit_trigger_and_report_carry_no_secret(runner_world, caplog):
    """Spec 035 (S2.4, S2.5, SC-004): an audit triggered from the console,
    claimed and reported with findings quoting planted tokens leaves neither
    in any response, header, log record, stored outcome or event."""
    from tests.runnerworld import _enrolled

    caplog.set_level(logging.DEBUG)
    api, alice, project = runner_world
    # A ghp_ token, and a 40-character opaque value no credential shape knows.
    planted = ["ghp_" + "Z" * 36, "Ab3" * 13 + "x"]
    # Bypass shapes: the opaque value behind a fingerprint's prefix, and one
    # split by slashes into runs each shorter than the opaque bound.
    fake_fp = f"sha256:{planted[1]}"
    planted.append("Kq7Zp2Lm9X/Wv4Rt8Yn3B/c5Hj1Df6Gs")
    # A 64-hex credential behind the prefix: fingerprint-shaped, unverified.
    planted.append("9c4e" * 16)
    hex_fp = f"sha256:{planted[3]}"
    seen: list[str] = []

    def keep(r):
        seen.append(r.text)
        seen.extend(f"{k}: {v}" for k, v in r.headers.items() if k != "set-cookie")
        return r

    # The project's prompt append enters the packet (FR-011): a token, a URL
    # with user and password, and one with user information alone.
    append = (
        f"Use {planted[0]}; mirror https://ci:{planted[1]}@git.example/acme "
        f"or https://{planted[1]}@git.example/acme. Seed {planted[1]}."
    )
    config = {"prompt_appends": {"audit": append}}
    r = alice.patch(alice.ws(f"/projects/{project}"), json={"config": config})
    assert r.status_code == 200, r.text
    repos = ["acme/api", "acme/control"]
    _info, runner = _enrolled(api, alice, repos=repos, protocol_max=24)
    api.fake.files[("acme/control", "main", "profile/api.md")] = (
        f"---\nprofile: 1\nkey: {planted[0]}\nnote: seed {planted[1]}\n---\n"
    )
    job = keep(
        alice.post(
            alice.ws(f"/projects/{project}/jobs"), json={"kind": "project_audit"}
        )
    ).json()
    claimed = keep(runner.claim(protocol_max=24)).json()["job"]
    assert claimed["job_id"] == job["id"]
    assert claimed["packet"]["prompt_append"] == (
        "Use [redacted]; mirror https://git.example/acme "
        "or https://git.example/acme. Seed [redacted]."
    )
    assert "@" not in claimed["packet"]["prompt_append"]  # no user information
    # A standalone opaque value in the profile is masked too (FR-011).
    profile = claimed["packet"]["profiles"]["api"]
    assert profile.endswith("note: seed [redacted]")
    assert [s for s in planted if s in profile] == []
    # The opaque value in fields beyond the texts: id, rule, an extra member
    # and its key, and a member of the outcome itself (SC-004).
    finding = {
        "id": planted[1],
        "repo": "acme/api",
        "path": "config/prod.env",
        "line": 1,
        "category": "secrets-and-credentials",
        "rule": planted[1],
        "extra": {planted[1]: [planted[1]], "plain": "kept"},
        "severity": "S1",
        "title": f"Token {planted[0]} and {planted[1]} committed {fake_fp} {hex_fp}",
        "evidence": f"TOKEN={planted[0]} SECRET={planted[1]}",
        "recommendation": f"Rotate {planted[1]}, {planted[2]} and {hex_fp}.",
        "confidence": "high",
    }
    # The finding's own fingerprint: verified, so kept wherever it is quoted.
    finding["fingerprint"] = fp = audit.fingerprint_of(finding)
    # A well-formed finding carrying the credential as its fingerprint and
    # the slash-split value as its path: accepted, never verified.
    forged = {**finding, "id": "f2", "rule": "token-in-log"}
    forged |= {"path": planted[2], "fingerprint": hex_fp}
    outcome = {
        "run": {"ok": True, "headline": f"found {planted[0]}"},
        "findings": [finding, forged],
        "summary": f"secret {planted[0]} {fake_fp} {planted[2]} {hex_fp}",
        "report": f"# Audit\n{planted[0]}\n`SECRET={planted[1]}`\n"
        f"| {fake_fp} | {planted[2]} | {hex_fp} | {fp} |\n",
        "meta": {"model_note": f"saw {planted[1]}"},
    }
    event = {
        "sequence": 1,
        "kind": "log",
        "detail": {
            "line": planted[0],
            "quoted": [f"SECRET={planted[1]}"],
            "bypass": [fake_fp, planted[2], hex_fp],
            planted[1]: "keyed",
        },
    }
    keep(runner.lease(claimed, "events", events=[event]))
    keep(runner.lease(claimed, "complete", outcome=outcome))
    # The report committed to the private control repository (US6): its
    # content, the action's row and the job's action list (SC-004).
    actions.run_due(api.app.state.services)
    (written,) = api.fake.content_writes
    assert written["app"] == "coder" and written["repo"] == "acme/control"
    assert f"| sha256:[redacted] | {fp} |" in written["content"]
    keep(alice.get(alice.ws(f"/jobs/{job['id']}")))
    keep(alice.get(alice.ws(f"/jobs/{job['id']}/events")))
    with api.db.transaction() as conn:
        stored = conn.execute(
            "SELECT a.outcome, j.packet, j.note FROM attempts a "
            "JOIN jobs j ON j.id = a.job_id WHERE a.job_id = %s",
            (job["id"],),
        ).fetchall()
        events = conn.execute(
            "SELECT e.detail FROM job_events e JOIN attempts a "
            "ON a.id = e.attempt_id WHERE a.job_id = %s",
            (job["id"],),
        ).fetchall()
        report_rows = conn.execute(
            "SELECT kind, payload, result, last_error FROM plane_actions "
            "WHERE job_id = %s",
            (job["id"],),
        ).fetchall()
    notes = {r["kind"]: r["result"]["note"] for r in report_rows}
    assert notes["audit_report"] == "created"
    # The findings filed as issues and the run's summary (US5): created as
    # Autop ATC, and no planted value in any title or body (SC-004).
    created = [w for w in api.fake.writes if w["what"] == "create_issue"]
    # The forged finding's unverified fingerprint is masked: dropped.
    assert [w["body"]["title"][:8] for w in created] == ["Audit S1", "Audit su"]
    assert {w["app"] for w in created} == {"atc"}
    assert all(f"Audit-finding: {fp}" in w["body"]["body"] for w in created[:1])
    filed = [f"{i['title']}\n{i['body']}" for i in api.fake.issues.values()]
    assert stored and stored[0]["outcome"]["findings"]
    kept = stored[0]["outcome"]["findings"][0]
    assert kept["fingerprint"] == fp  # a verified fingerprint is kept
    assert f"| sha256:[redacted] | {fp} |" in stored[0]["outcome"]["report"]
    title = (
        "Token [redacted] and [redacted] committed sha256:[redacted] sha256:[redacted]"
    )
    assert kept["title"] == title  # readable; no fingerprint-shaped bypass
    assert kept["id"] == kept["rule"] == "[redacted]"
    assert kept["extra"] == {"[redacted]": ["[redacted]"], "plain": "kept"}
    assert kept["path"] == "config/prod.env" and kept["repo"] == "acme/api"
    unverified = stored[0]["outcome"]["findings"][1]
    assert unverified["fingerprint"] == "sha256:[redacted]"
    assert unverified["path"] == "[redacted]"  # masked whole, not per segment
    assert stored[0]["outcome"]["meta"] == {"model_note": "saw [redacted]"}
    quoted = [r["detail"]["quoted"] for r in events if "quoted" in r["detail"]]
    assert quoted == [["[redacted]"]]  # the runner's log event, masked
    bypass = [r["detail"]["bypass"] for r in events if "bypass" in r["detail"]]
    assert bypass == [["sha256:[redacted]", "[redacted]", "sha256:[redacted]"]]
    keyed = [r["detail"] for r in events if "keyed" in r["detail"].values()]
    assert keyed and all(d["[redacted]"] == "keyed" for d in keyed)  # a key too
    haystack = "\n".join(
        [
            *seen,
            *(str(dict(r)) for r in stored),
            *(str(r["detail"]) for r in events),
            *(str(dict(r)) for r in report_rows),
            *(str(w) for w in api.fake.content_writes),
            *filed,
            *(str(w) for w in created),
            *(f"{r.getMessage()} {r.exc_text or ''}" for r in caplog.records),
            *(JsonFormatter().format(r) for r in caplog.records),
        ]
    )
    secrets = [*planted, *api.fake.inst_tokens, runner.token]
    assert [s for s in secrets if s in haystack] == []
