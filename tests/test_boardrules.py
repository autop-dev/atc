"""Pure-rule tests for the deterministic board sweep's rules and pick.

Ported from the Autopilot core's `tests/test_boardsweep.py` (the pure-rule
tests only: no gh, no subprocess, no Fx/run_sweep, no cache or rate-limit
tests). Rules take snapshot dicts and return effect tuples.

Name mapping (core `boardsweep` -> `atc.flows.boardrules`):
- `rule_*`, `priority_key`, `priority_label`, `parse_blockers`, `valid_ref`,
  `attach_unlinked_prs`, `open_blockers`, `blocker_refs`,
  `epic_branch_sources`: same names.
- `pick(...)` -> `pick_with_trace(...)[:2]`; `_skip_reason` -> `skip_reason`;
  `_priority_rank` -> `priority_rank`; `_card_from` -> `card_from`;
  `_pr_from_open_row` -> `pr_from_open_row`; `_is_coder_draft` ->
  `is_coder_draft`; `_stranded_draft_hold_refs` -> `stranded_draft_hold_refs`.
- The reactive label `autopilot` is `autop` (D35); the coder App is
  `autop-coder[bot]`. `config.QUESTION_LABEL` -> `rules.QUESTION_LABEL`.
"""

import datetime as _dt

import pytest

from atc.flows import boardrules as rules

CODER_BOT = "autop-coder[bot]"


def card(*, autop=True, **kw):
    base = {
        "status": "Todo",
        "repo": "o/r",
        "number": 1,
        "ref": "o/r#1",
        "state": "OPEN",
        "labels": set(),
        "body": "",
        "parent": None,
        "parent_is_sub": False,
        "subs_total": 0,
        "subs_closed": 0,
        "prs": [],
        "prs_complete": True,
    }
    base.update(kw)
    # Every pickable card opts in with the label; `autop=False` is a
    # person's own card on the shared board.
    base["labels"] = set(base["labels"]) | ({"autop"} if autop else set())
    base["ref"] = f"{base['repo']}#{base['number']}"
    base.setdefault("board_order", base["number"])
    # card_id defaults to "c<number>" so multi-card tests don't collide.
    base.setdefault("card_id", f"c{base['number']}")
    return base


def pr(**kw):
    base = {
        "number": 40,
        "repo": "o/r",
        "state": "OPEN",
        "is_draft": False,
        "merge_state": "CLEAN",
        "base": "main",
        "head": "feat/issue-1",
        "labels": set(),
    }
    base.update(kw)
    return base


def pick(cards, **kw):
    return rules.pick_with_trace(cards, **kw)[:2]


def _details(**kw):
    base = {
        "id": "I_x",
        "number": 1,
        "state": "OPEN",
        "body": "",
        "labels": {"nodes": []},
        "parent": None,
        "subIssuesSummary": {"total": 0, "completed": 0},
        "closedByPullRequestsReferences": {"nodes": []},
    }
    base.update(kw)
    return base


def _row(**kw):
    base = {
        "number": 621,
        "state": "OPEN",
        "isDraft": False,
        "mergeStateStatus": "DIRTY",
        "baseRefName": "epic/x",
        "headRefName": "feat/issue-599",
        "body": "Closes #599",
        "labels": [],
    }
    base.update(kw)
    return base


# --- ref validation -------------------------------------------------------


def test_valid_ref():
    assert rules.valid_ref("owner/repo#12")
    assert not rules.valid_ref("owner/repo#")
    assert not rules.valid_ref('o/r"){evil}#1')
    assert not rules.valid_ref("#12")


@pytest.mark.parametrize(
    "line,owner,expected",
    [
        ("Direct repositories: acme/docs", "", ["acme/docs"]),
        ("Direct repository: docs", "acme", ["acme/docs"]),
        ("Direct repositories: docs and api", "acme", ["acme/docs", "acme/api"]),
        ("Direct repositories: TBD", "acme", []),
        ("No direct declaration", "acme", None),
    ],
)
def test_direct_repos_line(line, owner, expected):
    assert rules.direct_repos(line, owner) == expected


def test_integration_repos_ignores_the_direct_line():
    body = "Direct repositories: acme/docs\nIntegration repositories: acme/api"
    assert rules.integration_repos(body, "acme") == ["acme/api"]


# --- priority -------------------------------------------------------------


def test_priority_key_orders_p0_first_and_unlabeled_last():
    cards = [
        card(number=3, labels={"P3"}),
        card(number=1, labels={"P0"}),
        card(number=2, labels=set()),
    ]
    ordered = sorted(cards, key=rules.priority_key)
    assert [c["number"] for c in ordered] == [1, 3, 2]


def test_priority_key_preserves_board_order_across_repositories():
    """Issue numbers are repository-local and must not reorder one board."""
    first = card(repo="o/receiver", number=61, labels={"P1"}, board_order=2)
    second = card(repo="o/control", number=6, labels={"P1"}, board_order=8)
    assert sorted([second, first], key=rules.priority_key) == [first, second]


def test_priority_label():
    assert rules.priority_label(card(labels={"P2", "bug"})) == "P2"
    assert rules.priority_label(card(labels=set())) == "P?"


def test_pick_skips_an_issue_whose_open_linked_pr_is_held():
    """atc#33: the pre-review cap labels only the draft; its In Progress
    issue must not re-run implement on every sweep while the PR is held."""
    held = card(
        number=20,
        status="In Progress",
        prs=[
            pr(number=33, is_draft=True, head="feat/issue-20", labels={"needs-human"})
        ],
    )
    merged_held = card(
        number=21,
        prs=[
            pr(number=34, state="MERGED", head="feat/issue-21", labels={"needs-human"})
        ],
    )
    picks, _left, trace = rules.pick_with_trace(
        [held, merged_held], working=set(), slots=2
    )
    assert [p[2] for p in picks] == [21]
    (skipped,) = [t for t in trace if t["decision"] == "skipped"]
    assert skipped["ref"] == "o/r#20"
    assert skipped["reason"] == "linked PR #33 has the needs-human label"


def test_pick_skips_needs_human_issue():
    """A timeout-cap hand-off must be a scheduler brake, not just a comment."""
    picks, todo_left, trace = rules.pick_with_trace(
        [card(number=306, labels={"P0", "needs-human"})], working=set(), slots=1
    )

    assert picks == []
    assert todo_left == 0
    assert trace == [
        {
            "ref": "o/r#306",
            "status": "Todo",
            "priority": "P0",
            "decision": "skipped",
            "reason": "needs-human label",
        }
    ]


# --- structured blockers --------------------------------------------------


def test_parse_blockers_lines():
    body = "intro\nBlocked-by: o/r#7\nblocked by: other/repo#9\ntext"
    assert rules.parse_blockers(body, "o/r") == ["o/r#7", "other/repo#9"]


def test_parse_blockers_short_ref_resolves_to_own_repo():
    assert rules.parse_blockers("Blocked-by: #5", "o/r") == ["o/r#5"]


def test_parse_blockers_freeform_is_none():
    assert rules.parse_blockers("waiting for DNS to propagate", "o/r") is None
    assert rules.parse_blockers("", "o/r") is None


def test_parse_blockers_ignores_malformed_ref_lines():
    # A Blocked-by line with no parsable ref does NOT count as structured.
    assert rules.parse_blockers("Blocked-by: the vendor", "o/r") is None


# --- cards ----------------------------------------------------------------


def test_card_from_prs_complete_false_when_totalcount_exceeds_nodes():
    """prs_complete must be False when totalCount > number of returned nodes."""
    item = {"card_id": "c1", "status": "Todo", "repo": "o/r", "number": 1}
    node = _details(
        closedByPullRequestsReferences={
            "totalCount": 15,
            "nodes": [
                {
                    "number": i,
                    "state": "MERGED",
                    "isDraft": False,
                    "mergeStateStatus": "MERGED",
                    "baseRefName": "main",
                    "headRefName": f"feat/{i}",
                    "repository": {"nameWithOwner": "o/r"},
                }
                for i in range(10)
            ],
        }
    )
    c = rules.card_from(item, node)
    assert c["prs_complete"] is False


def test_card_from_prs_complete_true_when_totalcount_matches():
    item = {"card_id": "c1", "status": "Todo", "repo": "o/r", "number": 1}
    node = _details(
        closedByPullRequestsReferences={
            "totalCount": 2,
            "nodes": [
                {
                    "number": i,
                    "state": "MERGED",
                    "isDraft": False,
                    "mergeStateStatus": "MERGED",
                    "baseRefName": "main",
                    "headRefName": f"feat/{i}",
                    "repository": {"nameWithOwner": "o/r"},
                }
                for i in range(2)
            ],
        }
    )
    c = rules.card_from(item, node)
    assert c["prs_complete"] is True
    # Port addition: the card carries the issue's node id.
    assert c["node_id"] == "I_x"


def test_linked_pr_without_listing_labels_fails_closed_before_conflict_fix():
    item = {"card_id": "c1", "status": "Ready for Review", "repo": "o/r", "number": 1}
    node = _details(
        closedByPullRequestsReferences={
            "totalCount": 1,
            "nodes": [
                {
                    "number": 40,
                    "state": "OPEN",
                    "isDraft": False,
                    "mergeStateStatus": "DIRTY",
                    "baseRefName": "main",
                    "headRefName": "feat/issue-1",
                    "repository": {"nameWithOwner": "o/r"},
                }
            ],
        }
    )

    c = rules.card_from(item, node)

    assert c["prs"][0]["labels_complete"] is False
    assert rules.rule_update_stale_prs([c]) == [
        ("note", "o/r#40: labels truncated — skipped")
    ]


def test_card_from_survives_unreadable_pr_nodes():
    """GitHub answers a linked PR the token cannot read with a null node and
    NO GraphQL error (live: example-co/mail-web#527, totalCount 1,
    nodes [null]). Dropping it silently would let rule_epic_finalize act as
    though the epic had no open PR, so the card degrades to incomplete."""
    item = {"card_id": "c1", "status": "Todo", "repo": "o/r", "number": 1}
    node = _details(
        closedByPullRequestsReferences={
            "totalCount": 2,
            "nodes": [
                None,
                {
                    "number": 7,
                    "state": "MERGED",
                    "isDraft": False,
                    "mergeStateStatus": "MERGED",
                    "baseRefName": "main",
                    "headRefName": "feat/7",
                    "repository": {"nameWithOwner": "o/r"},
                },
            ],
        }
    )
    c = rules.card_from(item, node)
    assert [p["number"] for p in c["prs"]] == [7]
    assert c["prs_complete"] is False


# --- rule: close merged ---------------------------------------------------


def test_close_merged_fires_only_when_every_pr_merged():
    done = card(number=1, status="In Progress", prs=[pr(state="MERGED", base="epic/x")])
    mixed = card(number=2, prs=[pr(state="MERGED"), pr(state="OPEN")])
    no_pr = card(number=3)
    closed = card(number=4, state="CLOSED", prs=[pr(state="MERGED")])
    fx = rules.rule_close_merged([done, mixed, no_pr, closed])
    assert fx == [("close_and_done", "o/r", 1, "o/r#40", done["card_id"])]


def test_close_merged_skips_card_with_truncated_pr_list():
    c = card(
        number=5, status="In Progress", prs_complete=False, prs=[pr(state="MERGED")]
    )
    fx = rules.rule_close_merged([c])
    assert len(fx) == 1 and fx[0][0] == "note"
    assert "truncated" in fx[0][1]


# --- rule: reconcile closed issue cards ----------------------------------


def test_reconcile_closed_cards_moves_only_stale_pickable_statuses_to_done():
    todo = card(number=1, state="CLOSED", status="Todo")
    progress = card(number=2, state="CLOSED", status="In Progress")
    done = card(number=3, state="CLOSED", status="Done")
    blocked = card(number=4, state="CLOSED", status="Blocked")

    assert rules.rule_reconcile_closed_cards([todo, progress, done, blocked]) == [
        ("set_status", todo["card_id"], "Done"),
        ("reconciled_closed", todo["ref"], todo["card_id"]),
        ("set_status", progress["card_id"], "Done"),
        ("reconciled_closed", progress["ref"], progress["card_id"]),
    ]


# --- rule: re-parent mis-nested sub-issues -------------------------------


def test_reparent_flags_double_nesting():
    ok = card(number=1, parent="o/r#9")
    bad = card(number=2, parent="o/r#9", parent_is_sub=True)
    assert rules.rule_reparent([ok, bad]) == [("reparent", "o/r#2")]


# --- rule: unblock --------------------------------------------------------


def test_unblock_when_all_structured_blockers_closed():
    c = card(number=1, status="Blocked", body="Blocked-by: o/r#5")
    fx = rules.rule_unblock([c], native={}, states={"o/r#5": "CLOSED"})
    assert fx == [("set_status", c["card_id"], "Todo"), ("unblocked", "o/r#1")]


def test_unblock_native_relations_win_over_body_lines():
    c = card(number=1, status="Blocked", body="Blocked-by: o/r#5")
    fx = rules.rule_unblock(
        [c], native={"o/r#1": ["o/r#6"]}, states={"o/r#5": "CLOSED", "o/r#6": "OPEN"}
    )
    assert fx == []  # native blocker #6 still open


def test_unblock_freeform_does_not_infer_human_work():
    c1 = card(number=1, status="Blocked", body="waiting on vendor")
    c2 = card(number=2, status="Blocked", labels={"needs-human"})
    fx = rules.rule_unblock([c1, c2], native={}, states={})
    assert fx == [("note", "o/r#1: freeform blocker — awaiting structured dependency")]


def test_unblock_releases_a_card_whose_blockers_were_removed():
    c = card(number=1, status="Blocked", body="re-scoped")
    fx = rules.rule_unblock([c], native={}, states={}, released={"o/r#1"})
    assert fx == [
        ("set_status", c["card_id"], "Todo"),
        ("unblocked", "o/r#1"),
        ("note", "o/r#1: blockers removed — released"),
    ]


def test_unblock_unread_blockers_neither_release_nor_escalate():
    c = card(number=1, status="Blocked", body="x")
    assert rules.rule_unblock([c], native={}, states={}, unread={"o/r#1"}) == []


def test_ordinary_unblock_unchanged():
    """Spec 023 US6 scenario 5: an ordinary card blocked by an epic unblocks
    when that epic closes, whatever pending follow-ups are held beside it;
    only the held (pending) ref is skipped, freeform scan included."""
    ordinary = card(number=1, status="Blocked", body="Blocked-by: o/r#5")
    pending = card(number=2, status="Blocked", body="Blocked-by: o/r#5")
    stripped = card(number=3, status="Blocked", body="edited away")
    states = {"o/r#5": "CLOSED"}
    held = {"o/r#2", "o/r#3"}
    plain = rules.rule_unblock([ordinary], native={}, states=states)
    fx = rules.rule_unblock(
        [ordinary, pending, stripped],
        native={},
        states=states,
        released={"o/r#3"},
        held=held,
    )
    assert fx == plain == [("set_status", "c1", "Todo"), ("unblocked", "o/r#1")]
    assert rules.freeform_blocked([stripped], native={}, held=held) == []
    assert rules.freeform_blocked([stripped], native={}) == [stripped]


def test_freeform_blocked_selects_only_escalation_candidates():
    plain = card(number=1, status="Blocked", body="x")
    structured = card(number=2, status="Blocked", body="Blocked-by: o/r#5")
    native = card(number=3, status="Blocked", body="x")
    held = card(number=4, status="Blocked", body="x", labels={"needs-human"})
    asked = card(number=5, status="Blocked", body="x", labels={rules.QUESTION_LABEL})
    busy = card(number=6, status="Blocked", body="x")
    unread = card(number=7, status="Blocked", body="x")
    todo = card(number=8, status="Todo", body="x")
    got = rules.freeform_blocked(
        [plain, structured, native, held, asked, busy, unread, todo],
        native={"o/r#3": ["o/r#9"]},
        working={"o/r#6"},
        unread={"o/r#7"},
    )
    assert [c["ref"] for c in got] == ["o/r#1"]


def test_unblock_open_blocker_leaves_card_alone():
    c = card(number=1, status="Blocked", body="Blocked-by: o/r#5")
    assert rules.rule_unblock([c], native={}, states={"o/r#5": "OPEN"}) == []


def test_ready_blocker_unblocks_blocked_card():
    c = card(number=1, status="Blocked", body="Blocked-by: o/r#5")
    assert rules.rule_unblock(
        [c], native={}, states={"o/r#5": "OPEN"}, ready={"o/r#5"}
    ) == [("set_status", "c1", "Todo"), ("unblocked", "o/r#1")]


def test_unblock_unknown_state_fails_safe():
    """A blocker whose state we could not fetch NEVER unblocks the card."""
    c = card(number=1, status="Blocked", body="Blocked-by: o/r#5")
    assert rules.rule_unblock([c], native={}, states={}) == []


def test_unblock_question_parked_card_leaves_it_blocked_without_escalation():
    c = card(status="Blocked", labels={rules.QUESTION_LABEL})
    assert rules.rule_unblock([c], native={}, states={}) == []


def test_unblock_question_resume_in_flight_leaves_card_alone_after_label_removed():
    c = card(status="Blocked", labels=set())
    assert rules.rule_unblock([c], native={}, states={}, working={c["ref"]}) == []


def test_todo_with_open_structured_blocker_is_moved_to_blocked():
    c = card(number=6, body="Blocked-by: o/receiver#61")
    blockers = rules.open_blockers([c], native={}, states={"o/receiver#61": "OPEN"})
    assert rules.rule_block_todo([c], blockers=blockers) == [
        ("set_status", c["card_id"], "Blocked"),
        ("blocked", "o/r#6", ("o/receiver#61",)),
    ]


def test_ready_blocker_does_not_block_todo():
    c = card(number=6, body="Blocked-by: o/receiver#61")
    blockers = rules.open_blockers(
        [c],
        native={},
        states={"o/receiver#61": "OPEN"},
        ready={"o/receiver#61"},
    )
    assert blockers == {}
    assert rules.rule_block_todo([c], blockers=blockers) == []


def test_unlabelled_or_unknown_blocker_stays_open():
    c = card(number=6, body="Blocked-by: o/receiver#61")
    expected = {"o/r#6": ("o/receiver#61",)}
    assert (
        rules.open_blockers([c], native={}, states={"o/receiver#61": "OPEN"})
        == expected
    )
    assert rules.open_blockers([c], native={}, states={}) == expected


def test_unknown_todo_blocker_state_fails_safe():
    c = card(number=6, body="Blocked-by: o/receiver#61")
    assert rules.open_blockers([c], native={}, states={}) == {
        "o/r#6": ("o/receiver#61",)
    }


# --- rule: PR freshness ---------------------------------------------------


def test_stale_autop_prs_spawn_conflict_fix_for_behind_and_dirty():
    c = card(
        number=1,
        status="Ready for Review",
        prs=[
            pr(number=40, merge_state="BEHIND", labels={"autop"}),
            pr(
                number=41,
                merge_state="DIRTY",
                head="feat/issue-1",
                labels={"autop"},
            ),
            pr(number=42, merge_state="DIRTY", is_draft=True),
        ],
    )
    fx = rules.rule_update_stale_prs([c])
    assert ("conflict_fix", "o/r", 40, "feat/issue-1") in fx
    assert ("conflict_fix", "o/r", 41, "feat/issue-1") in fx
    assert ("note", "o/r#42: draft PR") in fx
    assert len(fx) == 3


def test_stale_prs_route_unlinked_and_done_card_prs_from_open_pr_rows():
    """Review follow-ups may have no closing link, or only a terminal card.

    Neither shape may make an open, conflicted autop PR invisible to the
    sweep: the bounded open-PR enumeration is the independent source of truth.
    """
    done = card(
        number=710,
        status="Done",
        prs=[
            pr(
                number=736,
                merge_state="DIRTY",
                head="fix/issue-710-review",
                labels={"autop"},
            )
        ],
    )
    rows = {
        "o/r": [
            _row(
                number=736,
                body="",
                headRefName="fix/issue-710-review",
                labels=[{"name": "autop"}],
            )
        ]
    }

    assert rules.rule_update_stale_prs([done], rows) == [
        ("conflict_fix", "o/r", 736, "fix/issue-710-review")
    ]


@pytest.mark.parametrize(
    ("row_changes", "reason"),
    [
        ({"isDraft": True, "labels": [{"name": "autop"}]}, "draft PR"),
        ({"labels": []}, "not autop-labeled"),
        (
            {"labels": [{"name": "autop"}, {"name": "needs-human"}]},
            "needs-human label",
        ),
        (
            {"headRefName": "", "labels": [{"name": "autop"}]},
            "missing head ref — skipped",
        ),
    ],
)
def test_open_pr_rows_keep_freshness_automation_brakes_visible(row_changes, reason):
    rows = {"o/r": [_row(number=736, body="", **row_changes)]}

    assert rules.rule_update_stale_prs([], rows) == [("note", f"o/r#736: {reason}")]


@pytest.mark.parametrize("legacy_label", ["hold", "human-review"])
def test_open_pr_rows_ignore_retired_hold_labels(legacy_label):
    rows = {
        "o/r": [
            _row(
                number=736,
                body="",
                labels=[{"name": "autop"}, {"name": legacy_label}],
            )
        ]
    }

    assert rules.rule_update_stale_prs([], rows) == [
        ("conflict_fix", "o/r", 736, "feat/issue-599")
    ]


def test_open_pr_rows_fail_closed_on_malformed_labels():
    rows = {"o/r": [_row(number=736, labels="autop")]}

    assert rules.rule_update_stale_prs([], rows) == [
        ("note", "o/r#736: labels truncated — skipped")
    ]


@pytest.mark.parametrize("is_draft", [None, 0])
def test_open_pr_rows_fail_closed_on_malformed_draft_status(is_draft):
    rows = {
        "o/r": [
            _row(
                number=736,
                isDraft=is_draft,
                labels=[{"name": "autop"}],
            )
        ]
    }

    assert rules.rule_update_stale_prs([], rows) == [
        ("note", "o/r#736: draft status malformed — skipped")
    ]


def test_open_pr_rows_fail_closed_on_missing_draft_status():
    row = _row(number=736, labels=[{"name": "autop"}])
    del row["isDraft"]

    assert rules.rule_update_stale_prs([], {"o/r": [row]}) == [
        ("note", "o/r#736: draft status malformed — skipped")
    ]


@pytest.mark.parametrize(
    ("labels", "reason"),
    [
        (set(), "not autop-labeled"),
        ({"autop", "needs-human"}, "needs-human label"),
    ],
)
def test_stale_prs_respect_automation_guards(labels, reason):
    c = card(
        status="Ready for Review",
        prs=[pr(number=40, merge_state="DIRTY", labels=labels)],
    )
    assert rules.rule_update_stale_prs([c]) == [("note", f"o/r#40: {reason}")]


@pytest.mark.parametrize("legacy_label", ["hold", "human-review"])
def test_stale_pr_with_retired_hold_label_still_spawns_conflict_fix(legacy_label):
    c = card(
        status="Ready for Review",
        prs=[
            pr(
                number=40,
                merge_state="DIRTY",
                labels={"autop", legacy_label},
            )
        ],
    )

    assert rules.rule_update_stale_prs([c]) == [
        ("conflict_fix", "o/r", 40, "feat/issue-1")
    ]


def test_freshness_only_on_rfr_and_blocked_and_dedups():
    todo = card(number=1, status="Todo", prs=[pr(number=40, merge_state="BEHIND")])
    a = card(
        number=2,
        status="Blocked",
        prs=[pr(number=50, merge_state="BEHIND", labels={"autop"})],
    )
    b = card(
        number=3,
        status="Blocked",
        prs=[pr(number=50, merge_state="BEHIND", labels={"autop"})],
    )
    fx = rules.rule_update_stale_prs([todo, a, b])
    assert fx == [("conflict_fix", "o/r", 50, "feat/issue-1")]


# --- rule: epic finalize --------------------------------------------------


def epic_family(epic_open_pr=None, branch="epic/blog", *, body="", sub_prs=None):
    epic = card(
        number=9,
        status="In Progress",
        subs_total=2,
        subs_closed=2,
        prs=[epic_open_pr] if epic_open_pr else [],
        body=body,
    )
    subs = [
        card(
            number=n,
            state="CLOSED",
            status="Done",
            parent="o/r#9",
            prs=(
                [pr(number=30 + n, state="MERGED", base=branch)]
                if sub_prs is None
                else list(sub_prs)
            ),
        )
        for n in (1, 2)
    ]
    return [epic, *subs]


def test_finalize_epic_derives_branch_and_fires():
    family = epic_family()
    epic = family[0]
    fx = rules.rule_finalize_epic(family)
    assert fx == [("epic_finalize", "o/r", 9, "epic/blog", epic["card_id"])]


def test_finalize_epic_uses_integration_branch_line():
    family = epic_family(body="Integration branch: epic/blog", sub_prs=[])
    epic = family[0]

    assert rules.rule_finalize_epic(family) == [
        ("epic_finalize", "o/r", 9, "epic/blog", epic["card_id"])
    ]


def test_finalize_epic_falls_back_to_sub_pr_bases_without_line():
    family = epic_family()
    epic = family[0]

    assert rules.rule_finalize_epic(family) == [
        ("epic_finalize", "o/r", 9, "epic/blog", epic["card_id"])
    ]


def test_finalize_epic_skips_when_finalizing_pr_open():
    fx = rules.rule_finalize_epic(
        epic_family(epic_open_pr=pr(number=60, head="epic/blog"))
    )
    assert fx == []


def test_finalize_epic_ambiguous_base_notes_and_skips():
    cards = epic_family()
    cards[2]["prs"][0]["base"] = "epic/other"
    fx = rules.rule_finalize_epic(cards)
    assert fx == [
        (
            "note",
            "o/r#9: no `Integration branch:` line and no merged epic/* sub-PR "
            "— skipped finalize",
        )
    ]


def test_finalize_epic_notes_when_line_and_bases_disagree():
    cards = epic_family(branch="epic/other", body="Integration branch: epic/blog")

    assert rules.rule_finalize_epic(cards) == [
        (
            "note",
            "o/r#9: Integration branch line (epic/blog) disagrees with merged "
            "sub-PR base(s) (epic/other) — skipped finalize",
        )
    ]


def test_finalize_epic_notes_when_no_source():
    assert rules.rule_finalize_epic(epic_family(sub_prs=[])) == [
        (
            "note",
            "o/r#9: no `Integration branch:` line and no merged epic/* sub-PR "
            "— skipped finalize",
        )
    ]


def test_finalize_epic_line_does_not_override_open_final_pr():
    assert (
        rules.rule_finalize_epic(
            epic_family(
                epic_open_pr=pr(number=60, head="epic/blog"),
                body="Integration branch: epic/blog",
            )
        )
        == []
    )


def test_finalize_epic_disagreement_does_not_override_open_final_pr():
    family = epic_family(branch="epic/other", body="Integration branch: epic/blog")
    family[1]["prs"].append(pr(number=60, head="epic/blog"))

    assert rules.rule_finalize_epic(family) == []


def test_finalize_epic_line_not_consulted_when_blocked_or_truncated(monkeypatch):
    def consulted(*args, **kwargs):
        raise AssertionError("integration branch sources must not be read")

    monkeypatch.setattr(rules, "epic_branch_sources", consulted)
    family = epic_family(body="Integration branch: epic/blog")
    assert rules.rule_finalize_epic(family, blockers={"o/r#9": ("o/r#22",)}) == [
        ("note", "o/r#9: finalize deferred — open blockers: o/r#22")
    ]

    family[1]["prs_complete"] = False
    assert rules.rule_finalize_epic(family) == [
        ("note", "o/r#9: linked-PR list truncated — skipped finalize")
    ]


def test_finalize_epic_refuses_direct_ship_without_integration_branch():
    fx = rules.rule_finalize_epic(epic_family(branch="main"))
    assert all(effect[0] == "note" for effect in fx)
    assert "no `Integration branch:`" in fx[0][1]


def test_finalize_epic_skips_when_sub_prs_have_no_evidence():
    family = epic_family(sub_prs=[])
    assert rules.rule_finalize_epic(family) == [
        (
            "note",
            "o/r#9: no `Integration branch:` line and no merged epic/* sub-PR "
            "— skipped finalize",
        )
    ]


def test_finalize_epic_skips_when_a_sub_pr_is_open():
    family = epic_family(branch="main")
    family[1]["prs"][0]["state"] = "OPEN"
    assert rules.rule_finalize_epic(family) == [
        ("note", "o/r#9: cannot derive epic branch — skipped finalize")
    ]


def test_finalize_epic_skips_when_epic_prs_truncated():
    family = epic_family()
    family[0]["prs_complete"] = False
    fx = rules.rule_finalize_epic(family)
    assert len(fx) == 1 and fx[0][0] == "note"
    assert "truncated" in fx[0][1]


def test_finalize_epic_skips_when_sub_prs_truncated():
    family = epic_family()
    family[1]["prs_complete"] = False  # one sub has truncated PR list
    fx = rules.rule_finalize_epic(family)
    assert len(fx) == 1 and fx[0][0] == "note"
    assert "truncated" in fx[0][1]


def test_finalize_epic_ignores_incomplete_or_closed_epics():
    open_subs = card(number=9, subs_total=2, subs_closed=1)
    closed = card(number=8, state="CLOSED", subs_total=2, subs_closed=2)
    assert rules.rule_finalize_epic([open_subs, closed]) == []


def test_finalize_epic_deferred_by_open_blockers():
    # D-599-1: a deploy-time human-task (`Blocked-by:` on the EPIC body) gates
    # the one epic→main PR — the finalizer defers until the blocker closes.
    family = epic_family()
    fx = rules.rule_finalize_epic(family, blockers={"o/r#9": ("o/r#22",)})
    assert fx == [("note", "o/r#9: finalize deferred — open blockers: o/r#22")]


def test_ready_blocker_of_an_epic_still_defers_finalize():
    family = epic_family()
    epic = family[0]
    blockers = rules.open_blockers(
        [epic],
        native={epic["ref"]: ["o/r#22"]},
        states={"o/r#22": "OPEN"},
        ready={"o/r#22"},
    )
    assert blockers == {epic["ref"]: ("o/r#22",)}
    assert rules.rule_finalize_epic(family, blockers=blockers) == [
        ("note", "o/r#9: finalize deferred — open blockers: o/r#22")
    ]


def test_finalize_epic_direct_ship_close_also_deferred_by_blockers():
    family = epic_family(branch="main")
    fx = rules.rule_finalize_epic(family, blockers={"o/r#9": ("o/r#22", "o/x#3")})
    assert fx == [("note", "o/r#9: finalize deferred — open blockers: o/r#22, o/x#3")]


def _with_open_human_sub():
    # mail-web#1388: a production migration filed as a sub-issue AND
    # a `Blocked-by:` of the epic.
    family = epic_family()
    family[0]["subs_total"] = 3
    family.append(card(number=3, status="Todo", parent="o/r#9", labels={"human-task"}))
    return family


def test_finalize_epic_runs_past_an_open_human_task_sub_that_blocks_the_epic():
    family = _with_open_human_sub()
    fx = rules.rule_finalize_epic(
        family, blockers={"o/r#9": ("o/r#3",)}, human_tasks={"o/r#3"}
    )
    assert fx == [("epic_finalize", "o/r", 9, "epic/blog", family[0]["card_id"])]


def test_finalize_epic_held_by_an_open_sub_the_deploy_gate_would_not_see():
    family = _with_open_human_sub()
    # Not a blocker of the epic: nothing would hold the merge on it.
    assert rules.rule_finalize_epic(family, human_tasks={"o/r#3"}) == []
    # A blocker whose labels are unknown is not a known human task.
    assert rules.rule_finalize_epic(family, blockers={"o/r#9": ("o/r#3",)}) == []
    # Off the board: the count of open sub-issues is not covered.
    assert (
        rules.rule_finalize_epic(
            family[:-1], blockers={"o/r#9": ("o/r#3",)}, human_tasks={"o/r#3"}
        )
        == []
    )


def test_finalize_epic_held_by_an_open_code_sub_beside_the_human_one():
    family = _with_open_human_sub()
    family[0]["subs_total"] = 4
    family.append(card(number=4, status="In Progress", parent="o/r#9"))
    fx = rules.rule_finalize_epic(
        family, blockers={"o/r#9": ("o/r#3",)}, human_tasks={"o/r#3"}
    )
    assert fx == []


def test_finalize_epic_runs_when_blockers_absent_or_for_other_cards():
    family = epic_family()
    epic = family[0]
    fx = rules.rule_finalize_epic(family, blockers={"o/r#999": ("o/r#22",)})
    assert fx == [("epic_finalize", "o/r", 9, "epic/blog", epic["card_id"])]


# --- unlinked-PR fallback --------------------------------------------------


def test_attach_unlinked_prs_fills_missing_github_link():
    # Live gap: GitHub sometimes creates NO closing link for a PR against a
    # non-default base (mail-web#621 → #599), so the card's PR list is
    # empty and rule_update_stale_prs never sees the DIRTY PR.
    c = card(number=599, status="Ready for Review")
    rules.attach_unlinked_prs([c], {"o/r": [_row()]})
    assert c["prs"] == [
        {
            "number": 621,
            "repo": "o/r",
            "state": "OPEN",
            "is_draft": False,
            "draft_status_complete": True,
            "merge_state": "DIRTY",
            "base": "epic/x",
            "head": "feat/issue-599",
            "labels": set(),
            "labels_complete": True,
            "author": "",
            "author_is_bot": False,
            "created_at": "",
            "body": "Closes #599",
            "native": False,
        }
    ]


def test_attach_unlinked_prs_never_duplicates_or_invents_cards():
    linked = card(number=1, prs=[pr(number=40)])
    rows = [
        _row(number=40, body="Closes #1"),
        _row(number=41, body="Closes #2"),  # no card #2 on the board
    ]
    rules.attach_unlinked_prs([linked], {"o/r": rows})
    assert [p["number"] for p in linked["prs"]] == [40]


def test_attach_unlinked_prs_enriches_linked_open_pr_labels():
    linked = card(
        number=1,
        prs=[pr(number=40, labels=set(), labels_complete=False)],
    )

    rules.attach_unlinked_prs(
        [linked],
        {
            "o/r": [
                _row(
                    number=40,
                    body="",
                    headRefName="review/fix",
                    labels=[{"name": "autop"}, {"name": "human-review"}],
                )
            ]
        },
    )

    assert linked["prs"][0]["labels"] == {"autop", "human-review"}
    assert linked["prs"][0]["labels_complete"] is True


def test_attach_unlinked_prs_uses_head_branch_convention_fallback():
    c = card(number=7)
    rules.attach_unlinked_prs([c], {"o/r": [_row(body="", headRefName="feat/issue-7")]})
    assert [p["number"] for p in c["prs"]] == [621]


def test_attach_unlinked_prs_does_not_remap_cross_repo_closing_ref():
    c = card(number=7)
    row = _row(body="Closes other/repo#7", headRefName="feat/issue-7")
    rules.attach_unlinked_prs([c], {"o/r": [row]})
    assert c["prs"] == []


def test_attach_unlinked_prs_ignores_non_open_rows():
    c = card(number=7)
    rules.attach_unlinked_prs([c], {"o/r": [_row(state="MERGED", body="Closes #7")]})
    assert c["prs"] == []


# --- rule: ready-for-review backstop --------------------------------------


def native(**kw):
    return pr(native=True, **kw)


def test_ready_for_review_backstop_moves_only_open_non_draft_prs():
    ready = card(number=1, status="In Progress", prs=[native(number=41)])
    draft = card(number=2, status="In Progress", prs=[native(number=42, is_draft=True)])
    closed = card(
        number=3, status="In Progress", prs=[native(number=43, state="CLOSED")]
    )
    blocked = card(number=4, status="Blocked", prs=[native(number=44)])
    todo = card(number=5, status="Todo", prs=[native(number=45)])

    assert rules.rule_ready_for_review_backstop(
        [ready, draft, closed, blocked, todo]
    ) == [("ready_backstop", ready["card_id"], "o/r", 1)]


def test_ready_backstop_with_merged_and_open_pr_does_not_close_issue():
    mixed = card(
        number=6,
        status="In Progress",
        prs=[native(number=40, state="MERGED"), native(number=41)],
    )

    assert rules.rule_close_merged([mixed]) == []
    assert rules.rule_ready_for_review_backstop([mixed]) == [
        ("ready_backstop", mixed["card_id"], "o/r", 6)
    ]


# --- native issue ↔ PR links (control spec 007) ----------------------------


def test_card_from_marks_github_links_native_and_enrichment_keeps_it():
    node = _details(
        number=7,
        closedByPullRequestsReferences={
            "totalCount": 1,
            "nodes": [{"number": 40, "state": "OPEN", "isDraft": True}],
        },
    )
    c = rules.card_from(
        {"card_id": "c7", "status": "In Progress", "repo": "o/r", "number": 7}, node
    )
    rules.attach_unlinked_prs(
        [c],
        {
            "o/r": [
                _row(number=40, body="Closes #7", isDraft=False),
                _row(number=41, body="Closes #7"),
            ]
        },
    )
    by_number = {p["number"]: p for p in c["prs"]}
    assert by_number[40]["native"] is True and by_number[40]["is_draft"] is False
    assert by_number[41]["native"] is False


def test_multiple_candidates_require_native_proof():
    inferred_ready = pr(number=41, native=False, labels={"autop"})
    native_draft = native(number=42, is_draft=True)
    c = card(number=7, status="In Progress", prs=[native_draft, inferred_ready])
    # Inference never qualifies a card for Ready for Review …
    assert rules.rule_ready_for_review_backstop([c]) == []
    # … one natively linked open non-draft candidate does.
    c["prs"].append(native(number=43))
    assert rules.rule_ready_for_review_backstop([c]) == [
        ("ready_backstop", "c7", "o/r", 7)
    ]
    # Missing provenance is not proof either.
    assert (
        rules.rule_ready_for_review_backstop(
            [card(number=8, status="In Progress", prs=[pr(number=44)])]
        )
        == []
    )


def test_link_repairs_select_only_eligible_inferred_same_repo_pairs():
    coder = {"author": "autop-coder[bot]", "author_is_bot": True}
    prs = [
        pr(number=40, native=False, labels={"autop"}),  # autop-labelled
        pr(number=41, native=False, is_draft=True, **coder),  # the coder's draft
        pr(number=42, native=False),  # a human's PR: never claimed
        pr(number=43, native=False, labels={"autop"}, state="CLOSED"),
        pr(number=44, native=False, labels={"autop"}, repo="o/other"),
        native(number=45, labels={"autop"}),  # already native
        pr(number=46, labels={"autop"}),  # unknown provenance: not inferred
        pr(number=47, native=False, author="mallory", author_is_bot=True),
    ]
    ready = card(number=7, status="Ready for Review", prs=prs)
    assert rules.rule_link_repairs([ready], coder_bot=CODER_BOT) == [
        ("link_repair", "o/r", 7, 40),
        ("link_repair", "o/r", 7, 41),
    ]
    assert (
        rules.rule_link_repairs([{**ready, "status": "Done"}], coder_bot=CODER_BOT)
        == []
    )
    assert (
        rules.rule_link_repairs([{**ready, "state": "CLOSED"}], coder_bot=CODER_BOT)
        == []
    )


# --- picking --------------------------------------------------------------


def test_pick_orders_by_priority_caps_slots_and_counts_rest():
    cards = [
        card(number=1, labels={"P2"}),
        card(number=2, labels={"P0"}),
        card(number=3, labels={"P1"}),
    ]
    picks, todo_left = pick(cards, working=set(), slots=2)
    assert [p[2] for p in picks] == [2, 3]  # P0 then P1
    assert todo_left == 1


def test_pick_reclaims_stale_in_progress_and_respects_working():
    stale = card(number=1, status="In Progress")  # not locked → stale
    claimed = card(number=2, status="In Progress")  # locked → working
    todo = card(number=3, status="Todo")
    picks, _ = pick([stale, claimed, todo], working={"o/r#2"}, slots=5)
    assert {p[2] for p in picks} == {1, 3}


def test_pick_skips_human_task_closed_and_blocked():
    cards = [
        card(number=1, labels={"human-task"}),
        card(number=2, state="CLOSED"),
        card(number=3, status="Blocked", body="Blocked-by: #9"),
        card(number=4),
    ]
    picks, todo_left = pick(cards, working=set(), slots=5)
    assert [p[2] for p in picks] == [4] and todo_left == 0


@pytest.mark.parametrize("status", ["Todo", "In Progress"])
def test_pick_skips_a_card_without_the_autop_label(status):
    """example-co/support-manual#11: a person's unlabelled card dragged to Todo
    was picked; the label, not the column, is the opt-in."""
    cards = [card(number=1, status=status, autop=False), card(number=2)]
    picks, todo_left, trace = rules.pick_with_trace(cards, working=set(), slots=5)
    assert [p[2] for p in picks] == [2] and todo_left == 0
    assert {
        "ref": "o/r#1",
        "decision": "skipped",
        "reason": "no autop label",
    }.items() <= trace[0].items()


def test_pick_keeps_the_more_specific_reason_for_an_unlabelled_held_card():
    held = card(number=1, labels={"needs-human"}, autop=False)
    done = card(number=2, status="Done", autop=False)
    _, _, trace = rules.pick_with_trace([held, done], working=set(), slots=5)
    assert [t["reason"] for t in trace] == [
        "needs-human label",
        "status Done is not pickable",
    ]


def test_pick_holds_an_untriaged_retro_proposal_in_todo():
    """Constitution V: the board add puts a filed proposal in Todo; it waits
    for a person's triage (a priority label), as the core's off-board one."""
    filed = card(number=1, labels={"retro-proposal", "autop"})
    triaged = card(number=2, labels={"retro-proposal", "autop", "P3"})
    moved = card(number=3, status="In Progress", labels={"retro-proposal", "autop"})
    picks, todo_left, trace = rules.pick_with_trace(
        [filed, triaged, moved], working=set(), slots=5
    )
    assert sorted(p[2] for p in picks) == [2, 3]
    assert todo_left == 0
    assert trace[0]["reason"] == "retro-proposal awaiting triage (no priority label)"


@pytest.mark.parametrize("status", ["Todo", "In Progress"])
def test_pick_skips_question_parked_cards_even_when_in_progress_is_stale(status):
    parked = card(number=1, status=status, labels={rules.QUESTION_LABEL})
    plain = card(number=2)

    picks, todo_left, trace = rules.pick_with_trace(
        [parked, plain], working=set(), slots=2
    )

    assert [p[2] for p in picks] == [2]
    assert todo_left == 0
    assert trace[0]["reason"] == "blocked-on-question label"


def test_pick_never_picks_epic_containers():
    """Cards with sub-issues are epic containers — their lifecycle is
    sub-issues → finalize → review, never a direct implement agent. An open
    Todo epic must not be picked and must not count toward todo_left."""
    epic = card(number=9, labels={"P0"}, subs_total=2, subs_closed=1)
    plain = card(number=4, labels={"P2"})
    picks, todo_left = pick([epic, plain], working=set(), slots=1)
    assert [p[2] for p in picks] == [4]
    assert todo_left == 0


def test_pick_never_picks_labeled_epic_without_subissues():
    """The canonical Epic label closes the zero-Story dispatch window."""
    epic = card(number=9, labels={"P0", "epic"})
    plain = card(number=4, labels={"P2"})
    picks, todo_left, trace = rules.pick_with_trace(
        [epic, plain], working=set(), slots=1
    )
    assert [p[2] for p in picks] == [4]
    assert todo_left == 0
    assert trace[0] == {
        "ref": "o/r#9",
        "status": "Todo",
        "priority": "P0",
        "decision": "skipped",
        "reason": "epic container (epic label)",
    }


def test_pick_emits_epic_and_status_effect():
    sub = card(number=5, labels={"P1"}, parent="o/r#9")
    picks, _ = pick([sub], working=set(), slots=1)
    assert picks == [("pick", "o/r", 5, "P1", "o/r#9", sub["card_id"])]


def test_pick_skips_open_dependency_and_promotes_its_on_board_root():
    dependent = card(
        repo="o/control",
        number=6,
        labels={"P1"},
        board_order=0,
        body="Blocked-by: o/receiver#61",
    )
    unrelated = card(repo="o/skills", number=30, labels={"P1"}, board_order=1)
    root = card(repo="o/receiver", number=61, labels={"P1"}, board_order=2)
    blockers = {dependent["ref"]: (root["ref"],)}

    picks, todo_left, trace = rules.pick_with_trace(
        [dependent, unrelated, root],
        working=set(),
        slots=1,
        blockers=blockers,
    )

    assert [p[1:3] for p in picks] == [("o/receiver", 61)]
    assert todo_left == 1
    verdict = next(row for row in trace if row["ref"] == dependent["ref"])
    assert verdict["decision"] == "skipped"
    assert verdict["reason"] == "open blockers: o/receiver#61"


def test_dependency_root_inherits_highest_dependent_priority_transitively():
    leaf = card(repo="o/a", number=1, labels={"P0"}, body="Blocked-by: o/b#2")
    middle = card(repo="o/b", number=2, labels={"P2"}, body="Blocked-by: o/c#3")
    root = card(repo="o/c", number=3, labels={"P3"})
    unrelated = card(repo="o/d", number=4, labels={"P1"})
    blockers = {leaf["ref"]: (middle["ref"],), middle["ref"]: (root["ref"],)}

    picks, _, _ = rules.pick_with_trace(
        [leaf, middle, unrelated, root],
        working=set(),
        slots=1,
        blockers=blockers,
    )

    assert picks[0][1:3] == ("o/c", 3)


# --- rule: pre-review stranded coder drafts ------------------------------


def _stranded_row(
    number,
    *,
    draft=True,
    author="autop-coder",
    author_type="Bot",
    age_min=30,
    labels=("autop",),
):
    created = _dt.datetime(2026, 9, 4, 12, 0, tzinfo=_dt.UTC) - _dt.timedelta(
        minutes=age_min
    )
    return {
        "number": number,
        "state": "OPEN",
        "isDraft": draft,
        "mergeStateStatus": "CLEAN",
        "baseRefName": "main",
        "headRefName": f"feat/issue-{number}",
        "labels": [{"name": n} for n in labels],
        "author": {"login": author, "__typename": author_type},
        "createdAt": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def test_stranded_draft_rule_selects_old_coder_drafts_only():
    now = _dt.datetime(2026, 9, 4, 12, 0, tzinfo=_dt.UTC)
    rows = {
        "o/r": [
            _stranded_row(1),  # stranded → pre_review
            _stranded_row(2, draft=False),  # ready already
            _stranded_row(3, author="example-user"),  # human draft
            _stranded_row(4, age_min=3),  # inside grace
            _stranded_row(5, labels=()),  # not autop
        ]
    }
    fx = rules.rule_pre_review_stranded_drafts(
        rows, now=now, grace_minutes=10, coder_bot=CODER_BOT
    )
    assert fx == [("pre_review", "o/r", 1)]


def test_stranded_draft_rule_matches_graphql_bot_login_forms():
    """The open-PR rows come from GraphQL, which reports an App author as the
    bare slug (`autop-coder`, typename Bot) — never `<slug>[bot]` as REST
    does, and `gh pr list` prefixes it as `app/<slug>`. The coder is
    configured in the REST form, so the rule must compare normalised logins or
    it never recognises a real coder draft."""
    now = _dt.datetime(2026, 9, 4, 12, 0, tzinfo=_dt.UTC)
    rows = {
        "o/r": [
            _stranded_row(1, author="autop-coder"),
            _stranded_row(2, author="app/autop-coder"),
            _stranded_row(3, author="Autop-Coder[bot]"),
            _stranded_row(4, author="autop-coder-2"),
            _stranded_row(5, author="example-user", author_type="User"),
            # A *user* account that shares the App's slug: same login key,
            # wrong typename. The sweep must not publish a human's draft.
            _stranded_row(6, author="autop-coder", author_type="User"),
            _stranded_row(7, author="autop-coder", author_type=None),
        ]
    }
    fx = rules.rule_pre_review_stranded_drafts(
        rows, now=now, grace_minutes=10, coder_bot=CODER_BOT
    )
    assert fx == [
        ("pre_review", "o/r", 1),
        ("pre_review", "o/r", 2),
        ("pre_review", "o/r", 3),
    ]


def test_stranded_draft_hold_refs_match_graphql_bot_login():
    rows = {
        "o/r": [
            _stranded_row(1, author="autop-coder", labels=("autop", "needs-human")),
            _stranded_row(2, author="example-user", labels=("autop", "needs-human")),
        ]
    }
    assert rules.stranded_draft_hold_refs(rows, coder_bot=CODER_BOT) == {"o/r#1"}


def test_stranded_draft_rule_reports_and_skips_needs_human_drafts():
    """A human hold outranks the sweep: re-enqueueing pre_review would publish
    the PR and restart the pr_review automation the label just stopped. The
    note keeps the skip visible instead of silently dropping the draft."""
    now = _dt.datetime(2026, 9, 4, 12, 0, tzinfo=_dt.UTC)
    rows = {
        "o/r": [
            _stranded_row(1, labels=("autop", "needs-human")),
            _stranded_row(2, labels=("autop", "hold")),
            _stranded_row(3),
        ]
    }
    fx = rules.rule_pre_review_stranded_drafts(
        rows, now=now, grace_minutes=10, coder_bot=CODER_BOT
    )
    assert fx == [
        ("note", "o/r#1: needs-human label"),
        ("pre_review", "o/r", 2),
        ("pre_review", "o/r", 3),
    ]


def test_stranded_draft_rule_does_not_repeat_existing_hold_notes():
    now = _dt.datetime(2026, 9, 4, 12, 0, tzinfo=_dt.UTC)
    fx = rules.rule_pre_review_stranded_drafts(
        {
            "o/r": [
                _stranded_row(1, labels=("autop", "needs-human")),
                _stranded_row(2, labels=("autop", "needs-human")),
            ]
        },
        now=now,
        grace_minutes=10,
        coder_bot=CODER_BOT,
        reported_holds={"o/r#1"},
    )

    assert fx == [("note", "o/r#2: needs-human label")]


def test_pr_from_open_row_exposes_author_and_created_at():
    p = rules.pr_from_open_row("o/r", _stranded_row(7))
    assert p["author"] == "autop-coder" and p["author_is_bot"] is True
    assert p["created_at"].endswith("Z")
    q = rules.pr_from_open_row(
        "o/r", {**_stranded_row(8), "author": None, "createdAt": 5}
    )
    assert q["author"] == "" and q["author_is_bot"] is False
    assert q["created_at"] == ""
    # A user account carrying the coder slug is not the coder.
    u = rules.pr_from_open_row("o/r", _stranded_row(9, author_type="User"))
    assert u["author"] == "autop-coder" and u["author_is_bot"] is False


# --- start order (core c81652d, the queue view) -----------------------------


def test_start_order_is_the_order_pick_with_trace_starts_cards_in():
    """One ordering for the pick and the queue view: priority (inherited by
    blockers), dependency roots, then board order — over any subset."""
    cards = [
        card(number=1, labels={"P2"}),
        card(number=2, labels={"P0"}),
        card(number=3, labels={"P2"}, board_order=0),
        card(number=4, labels={"P3"}),
    ]
    blockers = {"o/r#2": ["o/r#4"]}  # #4 blocks a P0: it inherits P0
    ordered = [c["number"] for c in rules.start_order(cards, cards, blockers)]
    assert ordered == [4, 2, 3, 1]
    _, _, trace = rules.pick_with_trace(
        [c for c in cards if c["number"] != 2], working=set(), slots=1, blockers={}
    )
    assert [t["ref"] for t in trace] == ["o/r#3", "o/r#1", "o/r#4"]
    subset = [c for c in cards if c["number"] in {1, 3}]
    assert [c["number"] for c in rules.start_order(cards, subset, {})] == [3, 1]


def test_picked_and_deferred_trace_rows_name_their_epic():
    sub = card(number=5, labels={"P1"}, parent="o/r#9")
    other = card(number=6, labels={"P2"})
    _, _, trace = rules.pick_with_trace([sub, other], working=set(), slots=1)
    assert [(t["ref"], t["decision"], t["epic"]) for t in trace] == [
        ("o/r#5", "picked", "o/r#9"),
        ("o/r#6", "deferred", None),
    ]


def _orphan_row(number, issue, *, labels=("autop",)):
    row = _stranded_row(number, labels=labels)
    row.update(headRefName=f"feat/issue-{issue}", body=f"Closes #{issue}")
    return row


def test_a_coder_draft_for_a_closed_issue_is_escalated_not_pre_reviewed():
    """runner#15: the draft outlived its issue (a person closed it); the
    stranded pass queued a pre-review every sweep that the builder refused on
    the closed issue's hold. It is escalated once instead."""
    now = _dt.datetime(2026, 9, 4, 12, 0, tzinfo=_dt.UTC)
    rows = {"o/r": [_orphan_row(15, 14), _orphan_row(16, 20)]}
    cards = [
        card(number=14, state="CLOSED", status="Done"),
        card(number=20, status="In Progress"),
    ]
    orphaned = rules.orphaned_coder_drafts(rows, cards, coder_bot=CODER_BOT)
    assert orphaned == {"o/r#15": ["o/r#14"]}
    fx = rules.rule_pre_review_stranded_drafts(
        rows, now=now, grace_minutes=10, coder_bot=CODER_BOT, orphaned=orphaned
    )
    assert fx == [
        ("escalate_orphan_draft", "o/r", 15, ["o/r#14"]),
        ("pre_review", "o/r", 16),
    ]
    reason = rules.orphaned_draft_reason(15, ["o/r#14"])
    assert "o/r#14, which is closed" in reason and "close the PR" in reason


def test_a_draft_for_an_issue_a_sibling_merge_completed_is_pre_reviewed():
    """mail-mcp#82: a person's PR merged and closed the issue while
    Autop's implement ran; the draft it then opened still gets pre-reviewed.
    Only a merge of another PR proves completion: a closed sibling, or this
    draft itself listed as linked, does not."""
    now = _dt.datetime(2026, 9, 4, 12, 0, tzinfo=_dt.UTC)
    rows = {"o/r": [_orphan_row(15, 14), _orphan_row(16, 20)]}
    own = pr(number=16, is_draft=True, head="feat/issue-20")
    cards = [
        card(
            number=14,
            state="CLOSED",
            status="Done",
            prs=[pr(number=13, state="MERGED", base="epic/9-x"), pr(number=15)],
        ),
        card(
            number=20,
            state="CLOSED",
            status="Done",
            prs=[pr(number=19, state="CLOSED"), own],
        ),
    ]
    orphaned = rules.orphaned_coder_drafts(rows, cards, coder_bot=CODER_BOT)
    assert orphaned == {"o/r#16": ["o/r#20"]}
    fx = rules.rule_pre_review_stranded_drafts(
        rows, now=now, grace_minutes=10, coder_bot=CODER_BOT, orphaned=orphaned
    )
    assert fx == [
        ("pre_review", "o/r", 15),
        ("escalate_orphan_draft", "o/r", 16, ["o/r#20"]),
    ]


def test_only_proof_of_a_closed_issue_orphans_a_draft():
    rows = {
        "o/r": [
            _orphan_row(15, 14),  # issue not on the board: unknown
            _orphan_row(17, 30, labels=("autop", "needs-human")),  # already held
        ]
    }
    cards = [card(number=30, state="CLOSED", status="Done")]
    assert rules.orphaned_coder_drafts(rows, cards, coder_bot=CODER_BOT) == {}
