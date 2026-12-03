"""Generated proposal-index prose must not become an unresolved GitHub hold."""

import pytest

from atc.db import Rejected
from atc.flows import authoring_filing
from tests import test_authoring_filing as filing
from tests.conftest import requires_db
from tests.test_authoring_filing import (
    _planned,
    _proposal,
    _proposed,
)


@pytest.fixture
def chat(api):
    return filing.chat.__wrapped__(api)


PLACEHOLDER = (
    "proposal item 2 / US2 — Story 2; "
    "resolve to its native issue reference when filing."
)


@requires_db
@pytest.mark.parametrize("prefix,suffix", [("", ""), ("> - ", "`")])
def test_existing_proposal_files_with_verified_placeholder(chat, prefix, suffix):
    w, svc, store, project, account = chat
    proposal = _proposal()
    proposal["items"][1]["body"] += (
        f"\n{prefix}Blocked-by: {suffix}{PLACEHOLDER}{suffix}\n"
        "\nKeep this explanation.\n"
    )
    session = _proposed(chat, proposal)
    authoring_filing.confirm(svc, store, session, project, account)
    actions = _planned(w)
    issue = next(p for k, d, p in actions if d.endswith(":1:issue"))
    link = next(p for k, d, p in actions if d.endswith(":1:link"))
    assert "proposal item" not in issue["body"]
    assert "Keep this explanation." in issue["body"]
    assert "Blocked-by: acme/app#100" in issue["body"]
    assert issue["blockers"] == [2]
    assert link["blocked_by"] == [2, "acme/app#100"]
    assert store.get(session.id).proposal == proposal
    # Confirmation retries preserve the same action identities and payloads.
    authoring_filing.confirm(svc, store, store.get(session.id), project, account)
    assert _planned(w) == actions


@requires_db
@pytest.mark.parametrize(
    "value",
    [
        PLACEHOLDER.replace("item 2", "item 3"),
        PLACEHOLDER.replace("Story 2", "Story 3"),
        PLACEHOLDER + " Also acme/app#999",
        "acme/app#999",
        "proposal item 2, proposal item 3",
        "proposal item 3",
        "none",
        "proposal item 2. Also acme/app#999",
        "proposal item 2; after item 3 lands",
    ],
)
def test_unverified_dependency_is_still_rejected_atomically(chat, value):
    w, svc, store, project, account = chat
    proposal = _proposal()
    proposal["items"][1]["body"] += f"\nBlocked-by: {value}\n"
    session = _proposed(chat, proposal)
    with pytest.raises(Rejected, match="Blocked-by"):
        authoring_filing.confirm(svc, store, session, project, account)
    assert store.get(session.id).state == "proposed"
    assert not w.actions()


@requires_db
@pytest.mark.parametrize(
    "line,kept",
    [
        ("Blocked-by: proposal item 2", None),
        ("Blocked by: proposal item 2.", None),
        ("> Blocked by: `item 2`", None),
        ("Blocked by: proposal item 2; P1 foundation.", "P1 foundation."),
    ],
)
def test_a_summary_of_the_declared_indices_files(chat, line, kept):
    # Session 2030-georgia-search-visibility: the agent restated `blocked_by`
    # in prose, which named no title and so was refused (F042-19).
    w, svc, store, project, account = chat
    proposal = _proposal()
    proposal["items"][1]["body"] += f"\n{line}\n"
    session = _proposed(chat, proposal)
    authoring_filing.confirm(svc, store, session, project, account)
    issue = next(p for k, d, p in _planned(w) if d.endswith(":1:issue"))
    assert "item 2" not in issue["body"]
    assert issue["blockers"] == [2]
    if kept:
        assert f"\n{kept}\n" in issue["body"]


@requires_db
def test_none_files_only_for_an_item_without_blockers(chat):
    w, svc, store, project, account = chat
    proposal = _proposal()
    proposal["items"][2]["body"] += "\nBlocked by: none; P1 foundation.\n"
    session = _proposed(chat, proposal)
    authoring_filing.confirm(svc, store, session, project, account)
    issue = next(p for k, d, p in _planned(w) if d.endswith(":2:issue"))
    assert "none" not in issue["body"] and "\nP1 foundation.\n" in issue["body"]


def test_a_list_of_several_indices_must_match_them_all():
    item = {"blocked_by": [1, 2, 3]}
    summary = authoring_filing._declared_summary
    assert summary("proposal item 1, proposal item 2, proposal item 3.", item) == ""
    assert summary("items 1, 2 and 3", item) == ""
    assert summary("proposal item 1, proposal item 2", item) is None
    assert summary("none", item) is None
    assert summary("none", {"blocked_by": []}) == ""
    assert summary(
        "proposal item 0. Starts after the release.", {"blocked_by": [0]}
    ) == ("Starts after the release.")
