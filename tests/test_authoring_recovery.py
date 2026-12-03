"""The authoring filing's interrupted steps (control spec 042 US13,
constitution III and IV): a body write whose history read failed or whose
executor crashed is reconciled before anything else, and no sweep picks an
item's issue before its links are written."""

from __future__ import annotations

import copy

import httpx
import pytest

from atc import authoring_actions
from atc.flows import authoring_filing
from atc.github import issues
from atc.github.client import GitHubUnavailable
from tests.conftest import requires_db
from tests.test_authoring_actions import _blocked_later, _chat, _confirm, _due, _issue
from tests.test_authoring_filing import _proposal
from tests.test_sweep import SCHEDULED, fast_poll, jobs, run_sweep  # noqa: F401

pytestmark = requires_db


@pytest.fixture
def chat(api):
    # Slots for every story: an unheld one is picked, never only deferred.
    return _chat(api, {**SCHEDULED, "scheduler": {"poll_minutes": 15, "max_agents": 4}})


@pytest.mark.parametrize("fault", ["unavailable", "crash"])
def test_an_edit_overwritten_by_an_interrupted_write_is_recovered(
    chat, monkeypatch, fault
):
    """Constitution III: a person's edit saved between the link step's read
    and its write, whose history read then fails (or whose executor dies),
    is found by the retry from the digests saved before the write and
    written again with the `Blocked-by:` line."""
    w, svc, store, project, account = chat
    fake = w.api.fake
    sid = _blocked_later(chat).id
    edit, history, broken = issues.edit_body, issues.body_edits, [True]

    def raced(client, token, repo, number, body):
        if not w.writes("patch"):  # the person saves first
            text = fake.issues[(repo, number)]["body"] + "\nA person's note."
            fake.edit_issue_body(repo, number, text)
        return edit(client, token, repo, number, body)

    def unreadable(client, token, repo, number):
        if broken:
            if fault == "crash":
                raise RuntimeError("the executor died")
            raise GitHubUnavailable(503, "query IssueBodyEdits")
        return history(client, token, repo, number)

    monkeypatch.setattr(issues, "edit_body", raced)
    monkeypatch.setattr(issues, "body_edits", unreadable)
    w.run_actions()
    story1 = _issue(fake, sid, 1)
    assert "A person's note." not in story1["body"]  # overwritten for now
    assert store.get(sid).state == "filing"
    broken.clear()
    if fault == "crash":  # failed for good: a later confirm runs it again
        authoring_filing.confirm(svc, store, store.get(sid), project, account)
    _due(w)
    w.run_actions()
    assert store.get(sid).state == "filed"
    story1, story3 = _issue(fake, sid, 1), _issue(fake, sid, 3)
    line = f"Blocked-by: acme/app#{story3['number']}"
    assert story1["body"].endswith(f"A person's note.\n{line}")
    assert story1["body"].count(line) == 1
    link = next(a for a in w.actions() if a["dedup_key"] == f"authoring:{sid}:1:link")
    assert "body_write" not in link["result"]


def test_an_edit_after_the_overwrite_is_kept_and_reported(chat, monkeypatch):
    """Constitution III: when the body changed again after the interrupted
    write, writing the lost version back would drop that change: it is
    kept, and the lost version is a `plane` message for a person."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    sid = _blocked_later(chat).id
    edit, history, broken = issues.edit_body, issues.body_edits, [True]

    def raced(client, token, repo, number, body):
        if not w.writes("patch"):
            text = fake.issues[(repo, number)]["body"] + "\nA person's note."
            fake.edit_issue_body(repo, number, text)
        return edit(client, token, repo, number, body)

    def unreadable(client, token, repo, number):
        if broken:
            raise GitHubUnavailable(503, "query IssueBodyEdits")
        return history(client, token, repo, number)

    monkeypatch.setattr(issues, "edit_body", raced)
    monkeypatch.setattr(issues, "body_edits", unreadable)
    w.run_actions()
    story1 = _issue(fake, sid, 1)
    later = story1["body"] + "\nA later edit."
    fake.edit_issue_body("acme/app", story1["number"], later)
    broken.clear()
    _due(w)
    w.run_actions()
    done = store.get(sid)
    assert done.state == "filed"
    assert _issue(fake, sid, 1)["body"] == later
    plane = [m.content for m in done.messages if m.role == "plane"]
    assert any(f"acme/app#{story1['number']}" in m for m in plane)


def test_an_item_is_never_picked_before_its_links(chat, monkeypatch):
    """Constitution IV: a story blocked only by an item S4.2 files after it
    is a `Todo` card before its `Blocked-by:` line and native link exist;
    while that later creation keeps failing, a sweep holds it, and once
    linked its open blocker does."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    proposal = copy.deepcopy(_proposal())
    proposal["items"][1]["blocked_by"] = [3]
    proposal["items"][3]["blocked_by"] = []
    sid = _confirm(chat, proposal).id
    create, failing = issues.create_issue, [True]

    def created(client, token, repo, **kw):
        if failing and kw["title"] == "Story 3":
            raise GitHubUnavailable(503, "POST /repos/{repo}/issues")
        return create(client, token, repo, **kw)

    monkeypatch.setattr(issues, "create_issue", created)
    w.run_actions()
    story1 = _issue(fake, sid, 1)
    ref = f"acme/app#{story1['number']}"
    assert fake.card("acme", 1, "acme/app", story1["number"])["status"] == "Todo"
    assert "Blocked-by" not in story1["body"]

    def reason(report) -> str:
        return next(t.get("reason") or "" for t in report["trace"] if t["ref"] == ref)

    report = run_sweep(w)
    assert ref not in [j["target"] for j in jobs(w.api, "implement")]
    assert authoring_filing.PICK_HOLD in reason(report)
    failing.clear()
    _due(w)
    w.run_actions()
    assert store.get(sid).state == "filed"
    story3 = _issue(fake, sid, 3)
    report = run_sweep(w)
    assert ref not in [j["target"] for j in jobs(w.api, "implement")]
    assert reason(report) == f"open blockers: acme/app#{story3['number']}"


def test_a_link_done_while_the_sweep_runs_still_holds_its_item(chat, monkeypatch):
    """Constitution IV: links written after the sweep read the board and
    its blockers are not in what it picks from: the hold query, run after
    them, still holds the item for this sweep, and the next one sees its
    open blocker."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    proposal = copy.deepcopy(_proposal())
    proposal["items"][1]["blocked_by"] = [3]
    proposal["items"][3]["blocked_by"] = []
    sid = _confirm(chat, proposal).id
    create, failing = issues.create_issue, [True]

    def created(client, token, repo, **kw):
        if failing and kw["title"] == "Story 3":
            raise GitHubUnavailable(503, "POST /repos/{repo}/issues")
        return create(client, token, repo, **kw)

    monkeypatch.setattr(issues, "create_issue", created)
    w.run_actions()
    story1 = _issue(fake, sid, 1)
    ref = f"acme/app#{story1['number']}"
    failing.clear()
    _due(w)
    unsettled = authoring_filing.unsettled

    def linked_meanwhile(conn, *args):
        w.run_actions()  # Story 3 filed, Story 1 linked: after the reads
        return unsettled(conn, *args)

    monkeypatch.setattr(authoring_filing, "unsettled", linked_meanwhile)
    report = run_sweep(w)
    assert store.get(sid).state == "filed"
    assert "Blocked-by" in _issue(fake, sid, 1)["body"]
    assert ref not in [j["target"] for j in jobs(w.api, "implement")]
    trace = next(t for t in report["trace"] if t["ref"] == ref)
    assert authoring_filing.PICK_HOLD in (trace.get("reason") or "")
    monkeypatch.setattr(authoring_filing, "unsettled", unsettled)
    report = run_sweep(w)
    assert ref not in [j["target"] for j in jobs(w.api, "implement")]
    trace = next(t for t in report["trace"] if t["ref"] == ref)
    assert (
        trace["reason"] == f"open blockers: acme/app#{_issue(fake, sid, 3)['number']}"
    )


def _interrupted(chat, monkeypatch, *, lands=True, drafts=0):
    """The link step of Story 1 interrupted after saving its body write's
    digests: a person's edit (after `drafts` earlier ones) raced its PATCH,
    which landed (or failed unsent), and its history read failed. Returns
    the session id and the switch that keeps the history unreadable."""
    w = chat[0]
    fake = w.api.fake
    sid = _blocked_later(chat).id
    edit, history, broken = issues.edit_body, issues.body_edits, [True]

    def raced(client, token, repo, number, body):
        if not w.writes("patch"):
            text = fake.issues[(repo, number)]["body"]
            for n in range(drafts):
                fake.edit_issue_body(repo, number, f"{text}\nDraft {n}.")
            fake.edit_issue_body(repo, number, text + "\nA person's note.")
        if not lands and broken:
            raise GitHubUnavailable(503, "PATCH /repos/{repo}/issues/{number}")
        return edit(client, token, repo, number, body)

    def unreadable(client, token, repo, number):
        if broken:
            raise GitHubUnavailable(503, "query IssueBodyEdits")
        return history(client, token, repo, number)

    monkeypatch.setattr(issues, "edit_body", raced)
    monkeypatch.setattr(issues, "body_edits", unreadable)
    w.run_actions()
    link = next(a for a in w.actions() if a["dedup_key"] == f"authoring:{sid}:1:link")
    assert "body_write" in link["result"]
    return sid, broken


def _plane(store, sid: str, ref: str) -> list[str]:
    messages = store.get(sid).messages
    return [m.content for m in messages if m.role == "plane" and ref in m.content]


def test_a_report_committed_before_an_interruption_is_never_repeated(chat, monkeypatch):
    """US13 scenario 3: the `plane` message about an overwritten version
    commits with the end of the body-write record, so a retry after an
    interruption right after it never posts it again."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    sid, broken = _interrupted(chat, monkeypatch)
    story1 = _issue(fake, sid, 1)
    later = story1["body"] + "\nA later edit."
    fake.edit_issue_body("acme/app", story1["number"], later)
    broken.clear()
    escalate, cut = authoring_actions._escalate, [True]

    def then_interrupted(*args):
        escalate(*args)
        if cut:
            cut.clear()
            raise GitHubUnavailable(0, "the executor's connection")

    monkeypatch.setattr(authoring_actions, "_escalate", then_interrupted)
    _due(w)
    w.run_actions()
    assert store.get(sid).state == "filing"
    _due(w)
    w.run_actions()
    assert store.get(sid).state == "filed"
    assert _issue(fake, sid, 1)["body"] == later
    assert len(_plane(store, sid, f"acme/app#{story1['number']}")) == 1


def test_a_write_its_history_no_longer_shows_is_reported(chat, monkeypatch):
    """Constitution III: when the pending write is out of the bounded edit
    history and the body differs, it may have overwritten a person's
    version: the body is kept and a person is told, never silently
    cleared."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    sid, broken = _interrupted(chat, monkeypatch)
    story1 = _issue(fake, sid, 1)
    for n in range(21):  # past the newest 20 `userContentEdits`
        text = _issue(fake, sid, 1)["body"] + f"\nEdit {n}."
        fake.edit_issue_body("acme/app", story1["number"], text)
    later = _issue(fake, sid, 1)["body"]
    broken.clear()
    _due(w)
    w.run_actions()
    assert store.get(sid).state == "filed"
    assert _issue(fake, sid, 1)["body"] == later
    (message,) = _plane(store, sid, f"acme/app#{story1['number']}")
    assert "no longer shows" in message


def test_a_write_behind_twenty_versions_is_found_in_the_newest(chat, monkeypatch):
    """Constitution III: GitHub lists an issue's edits newest first, so a
    pending write after more than 20 versions is in the newest ones read:
    the person's version it overwrote is written again with the line."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    sid, broken = _interrupted(chat, monkeypatch, drafts=21)
    story1 = _issue(fake, sid, 1)
    assert len(fake.body_edits[("acme/app", story1["number"])]) > 20
    broken.clear()
    _due(w)
    w.run_actions()
    assert store.get(sid).state == "filed"
    story1, story3 = _issue(fake, sid, 1), _issue(fake, sid, 3)
    line = f"Blocked-by: acme/app#{story3['number']}"
    assert story1["body"].endswith(f"A person's note.\n{line}")
    assert story1["body"].count(line) == 1
    assert _plane(store, sid, f"acme/app#{story1['number']}") == []


@pytest.mark.parametrize("unshown", ["deleted", "cut"])
def test_a_write_whose_replaced_version_is_unshown_is_reported(
    chat, monkeypatch, unshown
):
    """Constitution III: the history shows the pending write but not the
    version it replaced (its text deleted, or out of the newest 20): a
    person's version may be lost, so the body is kept and a person is
    told once, never "nothing lost"."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    sid, broken = _interrupted(chat, monkeypatch)
    story1 = _issue(fake, sid, 1)
    edits = fake.body_edits[("acme/app", story1["number"])]
    if unshown == "deleted":
        note = next(e for e in edits if "A person's note." in (e["diff"] or ""))
        note["diff"] = None
    else:
        for n in range(19):  # the pending write is the oldest of the 20
            text = _issue(fake, sid, 1)["body"] + f"\nEdit {n}."
            fake.edit_issue_body("acme/app", story1["number"], text)
    kept = _issue(fake, sid, 1)["body"]
    broken.clear()
    _due(w)
    w.run_actions()
    assert store.get(sid).state == "filed"
    assert _issue(fake, sid, 1)["body"] == kept
    (message,) = _plane(store, sid, f"acme/app#{story1['number']}")
    assert "no longer shows" in message
    link = next(a for a in w.actions() if a["dedup_key"] == f"authoring:{sid}:1:link")
    assert "body_write" not in link["result"]


def test_a_write_just_read_back_without_its_predecessor_is_reported(chat, monkeypatch):
    """Constitution III: the history read right after the write shows it
    but has no text for the version before it: a person is told once, in
    the transaction that ends the body-write record."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    sid = _blocked_later(chat).id
    edit, history = issues.edit_body, issues.body_edits

    def raced(client, token, repo, number, body):
        if not w.writes("patch"):
            text = fake.issues[(repo, number)]["body"] + "\nA person's note."
            fake.edit_issue_body(repo, number, text)
        return edit(client, token, repo, number, body)

    def deleted(client, token, repo, number):
        edits, whole = history(client, token, repo, number)
        edits = copy.deepcopy(edits)
        if len(edits) > 1 and "A person's note." in (edits[-2]["diff"] or ""):
            edits[-2]["diff"] = None  # the version before ours
        return edits, whole

    monkeypatch.setattr(issues, "edit_body", raced)
    monkeypatch.setattr(issues, "body_edits", deleted)
    w.run_actions()
    _due(w)
    w.run_actions()
    assert store.get(sid).state == "filed"
    story1, story3 = _issue(fake, sid, 1), _issue(fake, sid, 3)
    assert story1["body"].count(f"Blocked-by: acme/app#{story3['number']}") == 1
    (message,) = _plane(store, sid, f"acme/app#{story1['number']}")
    assert "no longer shows" in message
    link = next(a for a in w.actions() if a["dedup_key"] == f"authoring:{sid}:1:link")
    assert "body_write" not in link["result"]


def test_a_write_that_never_landed_is_written_without_a_report(chat, monkeypatch):
    """The whole history without the pending write, every text kept: its
    PATCH never reached GitHub, so the retry writes the line and tells no
    one."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    sid, broken = _interrupted(chat, monkeypatch, lands=False)
    broken.clear()
    _due(w)
    w.run_actions()
    assert store.get(sid).state == "filed"
    story1, story3 = _issue(fake, sid, 1), _issue(fake, sid, 3)
    assert story1["body"].endswith(
        f"A person's note.\nBlocked-by: acme/app#{story3['number']}"
    )
    assert _plane(store, sid, f"acme/app#{story1['number']}") == []


def test_an_unreadable_history_records_the_items_error(chat, monkeypatch):
    """US13 scenario 1: a history answer that is not JSON is GitHub's
    failure: the link step records the item's error beside its issue and
    retries, never an unhandled decoding error."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    sid, broken = _interrupted(chat, monkeypatch)
    broken.clear()
    page = httpx.Response(200, text="<html>upstream error</html>")
    monkeypatch.setattr(fake, "_body_edits", lambda bearer, body: page)
    _due(w)
    w.run_actions()
    session = store.get(sid)
    assert session.state == "filing"
    entry = session.filing["items"]["1"]
    story1 = _issue(fake, sid, 1)
    assert entry["issue"] == f"acme/app#{story1['number']}"
    assert "query IssueBodyEdits (unreadable body)" in entry["error"]


def test_edits_saved_within_one_timestamp_keep_their_order():
    """Constitution III: GitHub lists edits newest first; ones saved within
    one `editedAt` keep that order, so a person's edit just before ours is
    still the version reported overwritten."""
    at = "2026-01-01T00:00:00Z"
    original, edit, ours = "original", "a person's edit", "ours"
    nodes = [{"editedAt": at, "diff": t} for t in (ours, edit, original)]
    found = {"totalCount": 3, "nodes": nodes}

    class Client:
        def graphql(self, *_args, **_kwargs):
            return {"repository": {"issue": {"userContentEdits": found}}}

    edits, whole = issues.body_edits(Client(), "token", "acme/app", 1)
    assert [e["diff"] for e in edits] == [original, edit, ours] and whole
    digest = authoring_actions._digest
    lost = authoring_actions._overwritten(edits, digest(original), digest(ours))
    assert lost == edit
