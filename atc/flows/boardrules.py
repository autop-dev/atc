"""The deterministic board sweep's pure half: cards, rules, and the pick.

Ported verbatim in behaviour from boardsweep.py @48839d0: `PRIORITIES`,
`priority_label`, `_priority_rank`, `priority_key` (227-265),
`parse_blockers` (267), `_card_from` (1082), `attach_unlinked_prs` (1136),
`_pr_from_open_row` (1178), `rule_close_merged` (1479),
`rule_reconcile_closed_cards` (1508), `rule_ready_for_review_backstop` (1523),
`rule_reparent` (1539), `_card_blocker_refs` / `blocker_refs` /
`open_blockers` (1548-1578), `rule_block_todo` (1580), `rule_unblock` (1591),
`rule_update_stale_prs` (1637), `_is_coder_draft` /
`_stranded_draft_hold_refs` / `rule_pre_review_stranded_drafts` (1689-1772),
`epic_branch_sources` / `derive_epic_branch` / `rule_finalize_epic`
(1775-1903), `_skip_reason` / `pick_with_trace` (1905-2012); a `human-task`
epic holds its sub-issues and its own finalize (core 5484f86, #433).

Autop names only (D35): the reactive label is `autop`, the coder is this
plane's Autop Coder App (compared by login key, bot-typed authors only).
Effects are tuples, as in the core; `atc.flows.sweep` executes them.
"""

from __future__ import annotations

import collections
import datetime as dt
import re
from typing import Any

from atc.flows import review_context as rc

PRIORITIES = ("P0", "P1", "P2", "P3")
QUESTION_LABEL = "blocked-on-question"
READY_LABEL = "release-ready"
HOLD_LABELS = ("needs-human",)
EPIC_LABEL = "epic"
AUTOP_LABEL = "autop"
RETRO_LABEL = "retro-proposal"
_REF_RE = re.compile(r"^[\w.-]+/[\w.-]+#\d+$")
_BLOCKED_LINE_RE = re.compile(r"^\s*blocked[- ]by:\s*(.+?)\s*$", re.IGNORECASE)
_BLOCKED_REF_RE = re.compile(r"(?:([\w.-]+/[\w.-]+))?#(\d+)")
INTEGRATION_BRANCH_RE = re.compile(
    r"Integration branch:\s*`?(epic/[A-Za-z0-9._/-]+?)`?\s*$", re.MULTILINE
)
# C14 mirrors the epic's product repositories on this line (spec 012).
INTEGRATION_REPOS_RE = re.compile(
    r"^\s*Integration repositor(?:y|ies):(.*)$", re.IGNORECASE | re.MULTILINE
)
DIRECT_REPOS_RE = re.compile(
    r"^\s*Direct repositor(?:y|ies):(.*)$", re.IGNORECASE | re.MULTILINE
)
_REPO_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# A bare repository name (`atc, runner`), as `Release order:` already accepts
# (`release_set.parse_order`): a project is organisation-bound, so the epic's
# own owner qualifies it (atc#59).
_BARE_ITEM_RE = re.compile(r"`?([A-Za-z0-9_.-]+)`?")
# `\band\b` would also cut a hyphenated name (`acme/brand-and-co`).
_LIST_ITEM_SPLIT_RE = re.compile(r",|\s+and\s+")
# Words an author writes for "not decided yet"; as `owner/none` they would
# send the release to a repository that does not exist.
_PLACEHOLDER_NAMES = frozenset(
    {"none", "tbd", "tba", "todo", "n/a", "na", "pending", "unknown", "later"}
)
# The list ends at its sentence: epic bodies continue the same line with
# prose ("Merge actual current main/release bases ..."), whose slashes are
# not repositories (atc#9). A period inside a name is never followed by
# whitespace, so it does not end the list.
_LIST_END_RE = re.compile(r"\.(?:\s|$)")
DEPENDENCY_STATUSES = frozenset({"Todo", "In Progress", "Blocked"})
FRESHNESS_STATUSES = frozenset({"Ready for Review", "Blocked"})


def valid_ref(ref: str) -> bool:
    return bool(_REF_RE.match(ref or ""))


def login_key(login: str) -> str:
    value = (login or "").strip().lower().removesuffix("[bot]")
    return value.removeprefix("app/")


def priority_label(card: dict) -> str:
    return next((p for p in PRIORITIES if p in card["labels"]), "P?")


def priority_rank(card: dict) -> int:
    label = priority_label(card)
    return PRIORITIES.index(label) if label in PRIORITIES else len(PRIORITIES)


def priority_key(card: dict, dependency_roots: frozenset[str] = frozenset()) -> tuple:
    order = card.get("board_order")
    if not isinstance(order, int):
        order = 10**12
    return (
        priority_rank(card),
        0 if card["ref"] in dependency_roots else 1,
        order,
        card["repo"],
        card["number"],
    )


def parse_blockers(body: str, own_repo: str) -> list[str] | None:
    refs: list[str] = []
    for line in (body or "").splitlines():
        m = _BLOCKED_LINE_RE.match(line)
        if not m:
            continue
        for repo, num in _BLOCKED_REF_RE.findall(m.group(1)):
            refs.append(f"{repo or own_repo}#{num}")
    return refs or None


# ── cards ────────────────────────────────────────────────────────────────────


def card_from(item: dict, node: dict) -> dict:
    parent = node.get("parent") or None
    parent_ref, parent_is_sub = None, False
    parent_labels: set[str] = set()
    if parent:
        prepo = (parent.get("repository") or {}).get("nameWithOwner") or item["repo"]
        parent_ref = f"{prepo}#{parent['number']}"
        parent_is_sub = bool(parent.get("parent"))
        parent_labels = {
            lb["name"] for lb in (parent.get("labels") or {}).get("nodes") or []
        }
    subs = node.get("subIssuesSummary") or {}
    block = node.get("closedByPullRequestsReferences") or {}
    # An unreadable linked PR is a null node: counting it keeps the list
    # honestly incomplete so close/finalize skip the card.
    nodes = [n for n in (block.get("nodes") or []) if n]
    total = block.get("totalCount")
    label_block = node.get("labels") or {}
    comment_nodes = (node.get("comments") or {}).get("nodes") or []
    latest = comment_nodes[-1] if comment_nodes else {}
    latest_id = latest.get("id") if isinstance(latest, dict) else None
    prs = [
        {
            "number": n["number"],
            "repo": (n.get("repository") or {}).get("nameWithOwner") or item["repo"],
            "state": n.get("state"),
            "is_draft": bool(n.get("isDraft")),
            "merge_state": (n.get("mergeStateStatus") or "").upper(),
            "base": n.get("baseRefName") or "",
            "head": n.get("headRefName") or "",
            "labels": set(),
            "labels_complete": False,
            # Spec 007: GitHub's own association, not an inferred candidate.
            "native": True,
        }
        for n in nodes
    ]
    return {
        **item,
        "ref": f"{item['repo']}#{item['number']}",
        "title": node.get("title") or item.get("title") or "",
        "state": node.get("state"),
        "body": node.get("body") or "",
        "labels": {lb["name"] for lb in label_block.get("nodes") or []},
        # The unchanged-implement fingerprint's issue half (core ca2c722):
        # a missing field stays None and the gate fails open on it.
        "labels_complete": (label_block.get("pageInfo") or {}).get("hasNextPage")
        is False,
        "updated_at": node.get("updatedAt"),
        "latest_comment": (
            ""
            if not comment_nodes and "comments" in node
            else latest_id
            if isinstance(latest_id, str)
            else None
        ),
        "node_id": node.get("id"),
        "parent": parent_ref,
        "parent_labels": parent_labels,
        "parent_is_sub": parent_is_sub,
        "subs_total": subs.get("total", 0),
        "subs_closed": subs.get("completed", 0),
        "prs": prs,
        "prs_complete": (total == len(nodes)) if total is not None else True,
    }


def pr_from_open_row(repo: str, row: object) -> dict | None:
    if not isinstance(row, dict):
        return None
    number = row.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        return None
    raw_labels = row.get("labels")
    labels_complete = isinstance(raw_labels, list) and all(
        isinstance(label, dict) and isinstance(label.get("name"), str)
        for label in raw_labels or []
    )
    if not isinstance(raw_labels, list):
        raw_labels = []
    state, draft = row.get("state"), row.get("isDraft")
    merge_state, base, head = (
        row.get("mergeStateStatus"),
        row.get("baseRefName"),
        row.get("headRefName"),
    )
    author = row.get("author")
    login = author.get("login") if isinstance(author, dict) else None
    kind = author.get("__typename") if isinstance(author, dict) else None
    created = row.get("createdAt")
    return {
        "number": number,
        "repo": repo,
        "state": state.upper() if isinstance(state, str) else "",
        "is_draft": draft if isinstance(draft, bool) else False,
        "draft_status_complete": isinstance(draft, bool),
        "merge_state": merge_state.upper() if isinstance(merge_state, str) else "",
        "base": base if isinstance(base, str) else "",
        "head": head if isinstance(head, str) else "",
        "labels": {
            label["name"]
            for label in raw_labels
            if isinstance(label, dict) and isinstance(label.get("name"), str)
        },
        "labels_complete": labels_complete,
        "author": login if isinstance(login, str) else "",
        "author_is_bot": kind == "Bot",
        "created_at": created if isinstance(created, str) else "",
        # eef7e7b: the timeout-draft marker is matched in the PR body.
        "body": row.get("body") if isinstance(row.get("body"), str) else "",
    }


def attach_unlinked_prs(cards: list[dict], rows_by_repo: dict) -> None:
    """Enrich linked PRs from the open-PR rows and fill closing-link holes
    (GitHub creates no closing reference for many non-default-base PRs). A
    filled hole is `native: False` (spec 007): a repair candidate for
    `rule_link_repairs`, never readiness proof; enrichment keeps provenance."""
    by_ref = {c["ref"]: c for c in cards}
    linked: dict[tuple[str, int], list[dict]] = collections.defaultdict(list)
    for c in cards:
        for p in c["prs"]:
            linked[(p["repo"], p["number"])].append(p)
    for repo, rows in rows_by_repo.items():
        if not isinstance(rows, list):
            continue
        for row in rows:
            p = pr_from_open_row(repo, row)
            if p is None or p["state"] != "OPEN":
                continue
            for existing in linked.get((repo, p["number"]), []):
                existing.update(p)
            for n in rc.closing_refs(
                row.get("body") or "", row.get("headRefName") or "", repo
            ):
                c = by_ref.get(f"{repo}#{n}")
                if c is None or any(
                    e["repo"] == repo and e["number"] == p["number"] for e in c["prs"]
                ):
                    continue
                c["prs"].append({**p, "native": False})


# ── rules ────────────────────────────────────────────────────────────────────


def rule_close_merged(cards: list[dict]) -> list[tuple]:
    out = []
    for c in cards:
        if c["status"] == "Done" or c["state"] != "OPEN" or not c["prs"]:
            continue
        if not c.get("prs_complete", True):
            out.append(
                ("note", f"{c['ref']}: linked-PR list truncated — skipped close check")
            )
            continue
        if all(p["state"] == "MERGED" for p in c["prs"]):
            first = c["prs"][0]
            out.append(
                (
                    "close_and_done",
                    c["repo"],
                    c["number"],
                    f"{first['repo']}#{first['number']}",
                    c["card_id"],
                )
            )
    return out


def rule_reconcile_closed_cards(cards: list[dict]) -> list[tuple]:
    out = []
    for c in cards:
        if c["state"] == "CLOSED" and c["status"] in {"Todo", "In Progress"}:
            out.append(("set_status", c["card_id"], "Done"))
            out.append(("reconciled_closed", c["ref"], c["card_id"]))
    return out


def rule_ready_for_review_backstop(cards: list[dict]) -> list[tuple]:
    """Spec 007: only a natively linked open non-draft PR qualifies, and the
    sweep re-proves it live (`ready_backstop`) before the move."""
    return [
        ("ready_backstop", c["card_id"], c["repo"], c["number"])
        for c in cards
        if c["status"] == "In Progress"
        and c["state"] == "OPEN"
        and any(
            p["state"] == "OPEN" and not p["is_draft"] and p.get("native")
            for p in c["prs"]
        )
    ]


def rule_link_repairs(cards: list[dict], *, coder_bot: str) -> list[tuple]:
    """Spec 007: each open issue's open same-repository Autop PR (the coder's,
    or `autop`-labelled) known only by inference needs its native link,
    whatever the card's status or the PR's draft state. Repair links only."""
    coder_key = login_key(coder_bot)
    return [
        ("link_repair", c["repo"], c["number"], p["number"])
        for c in cards
        if c["state"] == "OPEN" and c["status"] != "Done"
        for p in c["prs"]
        if p.get("native") is False
        and p["state"] == "OPEN"
        and p["repo"] == c["repo"]
        and (
            AUTOP_LABEL in p["labels"]
            or (p.get("author_is_bot") and login_key(p.get("author", "")) == coder_key)
        )
    ]


def rule_reparent(cards: list[dict]) -> list[tuple]:
    return [("reparent", c["ref"]) for c in cards if c["parent_is_sub"]]


def card_blocker_refs(card: dict, native: dict) -> tuple[str, ...]:
    refs = native.get(card["ref"]) or parse_blockers(card["body"], card["repo"])
    return tuple(dict.fromkeys(refs or ()))


def blocker_refs(cards: list[dict], native: dict) -> set[str]:
    out: set[str] = set()
    for c in cards:
        if c["status"] in DEPENDENCY_STATUSES:
            out.update(card_blocker_refs(c, native))
    return out


def open_blockers(
    cards: list[dict],
    *,
    native: dict,
    states: dict,
    ready: set[str] | frozenset[str] = frozenset(),
) -> dict:
    """Missing state counts as open: a failed read delays, never launches."""
    out = {}
    for c in cards:
        if c["status"] not in DEPENDENCY_STATUSES:
            continue
        story = EPIC_LABEL not in c["labels"] and not c.get("subs_total", 0)
        opened = tuple(
            r
            for r in card_blocker_refs(c, native)
            if states.get(r, "OPEN") == "OPEN" and (not story or r not in ready)
        )
        if opened:
            out[c["ref"]] = opened
    return out


def rule_block_todo(cards: list[dict], *, blockers: dict) -> list[tuple]:
    out = []
    for c in cards:
        refs = blockers.get(c["ref"])
        if c["status"] == "Todo" and refs:
            out.append(("set_status", c["card_id"], "Blocked"))
            out.append(("blocked", c["ref"], tuple(refs)))
    return out


def freeform_blocked(
    cards: list[dict],
    *,
    native: dict,
    working: set[str] | None = None,
    unread: set[str] | frozenset[str] = frozenset(),
    held: set[str] | frozenset[str] = frozenset(),
) -> list[dict]:
    """Blocked cards `rule_unblock` would report as freeform: no structured
    blocker, a successful native read, not parked on a question, not worked
    on, not already escalated, not `held`. Their timelines tell a removed
    blocker apart."""
    working = working or set()
    return [
        c
        for c in cards
        if c["status"] == "Blocked"
        and c["ref"] not in working
        and c["ref"].lower() not in held
        and c["ref"] not in unread
        and QUESTION_LABEL not in c["labels"]
        and "needs-human" not in c["labels"]
        and not card_blocker_refs(c, native)
    ]


def rule_unblock(
    cards: list[dict],
    *,
    native: dict,
    states: dict,
    working: set[str] | None = None,
    released: set[str] | frozenset[str] = frozenset(),
    unread: set[str] | frozenset[str] = frozenset(),
    held: set[str] | frozenset[str] = frozenset(),
    ready: set[str] | frozenset[str] = frozenset(),
) -> list[tuple]:
    """`released`: blocker-less cards whose structured blockers a person
    removed — the card waited on them, so it goes back to Todo instead of
    reporting as freeform. `unread`: refs whose blocker or timeline read
    failed — an empty blocker list there is unknown, so nothing happens.
    `held`: lowercase refs of post-release follow-ups still pending
    (`human_followup_gate`, spec 023 US6) — only that gate releases them,
    whatever their blockers, labels or body say."""
    out = []
    working = working or set()
    for c in cards:
        if c["status"] != "Blocked" or c["ref"] in working:
            continue
        if c["ref"].lower() in held:
            continue
        if QUESTION_LABEL in c["labels"]:
            continue  # the label-removal webhook is the only resume trigger
        refs = card_blocker_refs(c, native)
        if not refs:
            if c["ref"] in unread:
                continue
            if c["ref"] in released:
                out.append(("set_status", c["card_id"], "Todo"))
                out.append(("unblocked", c["ref"]))
                out.append(("note", f"{c['ref']}: blockers removed — released"))
            elif "needs-human" not in c["labels"]:
                # A board state is not evidence of an exclusively human action.
                # Preserve the hold without manufacturing a human requirement.
                out.append(
                    (
                        "note",
                        f"{c['ref']}: freeform blocker — awaiting structured dependency",
                    )
                )
            continue
        story = EPIC_LABEL not in c["labels"] and not c.get("subs_total", 0)
        if all(states.get(r, "OPEN") != "OPEN" or (story and r in ready) for r in refs):
            out.append(("set_status", c["card_id"], "Todo"))
            out.append(("unblocked", c["ref"]))
    return out


def rule_update_stale_prs(
    cards: list[dict], rows_by_repo: dict | None = None
) -> list[tuple]:
    out, seen, candidates = [], set(), []
    for c in cards:
        if c["status"] in FRESHNESS_STATUSES:
            candidates.extend(c["prs"])
    for repo, rows in sorted((rows_by_repo or {}).items()):
        if isinstance(rows, list):
            candidates.extend(
                p for row in rows if (p := pr_from_open_row(repo, row)) is not None
            )
    for p in candidates:
        key = (p["repo"], p["number"])
        if p["state"] != "OPEN" or key in seen:
            continue
        if p["merge_state"] not in {"BEHIND", "DIRTY", "CONFLICTING"}:
            continue
        seen.add(key)
        labels = p.get("labels") or set()
        ref = f"{p['repo']}#{p['number']}"
        if not p.get("draft_status_complete", True):
            out.append(("note", f"{ref}: draft status malformed — skipped"))
        elif p["is_draft"]:
            out.append(("note", f"{ref}: draft PR"))
        elif not p.get("labels_complete", True):
            out.append(("note", f"{ref}: labels truncated — skipped"))
        elif AUTOP_LABEL not in labels:
            out.append(("note", f"{ref}: not autop-labeled"))
        elif held := next((h for h in HOLD_LABELS if h in labels), ""):
            out.append(("note", f"{ref}: {held} label"))
        elif not p["head"]:
            out.append(("note", f"{ref}: missing head ref — skipped"))
        else:
            out.append(("conflict_fix", p["repo"], p["number"], p["head"]))
    return out


def is_coder_draft(p: dict | None, *, coder_key: str) -> bool:
    if p is None or p["state"] != "OPEN" or not p["is_draft"]:
        return False
    if not p["author_is_bot"] or login_key(p["author"]) != coder_key:
        return False
    return AUTOP_LABEL in p["labels"]


def stranded_draft_hold_refs(rows_by_repo: dict | None, *, coder_bot: str) -> set[str]:
    out = set()
    coder_key = login_key(coder_bot)
    for repo, rows in sorted((rows_by_repo or {}).items()):
        if not isinstance(rows, list):
            continue
        for row in rows:
            p = pr_from_open_row(repo, row)
            if is_coder_draft(p, coder_key=coder_key) and any(
                h in p["labels"] for h in HOLD_LABELS
            ):
                out.add(f"{repo}#{p['number']}")
    return out


HUMAN_DRAFT_REASON = "human-draft-stalled"
_ISSUE_BRANCH = re.compile(r"feat/issue-([1-9]\d*)")


def stalled_human_drafts(
    rows_by_repo: dict | None, cards: list[dict], *, coder_bot: str
) -> dict[str, str]:
    """{PR ref: card ref} for an open `autop` draft that a person (not the
    Coder App) opened from an issue branch whose card is Ready for Review.
    Nothing automatic moves it: stranded-draft pre-review takes only the
    coder's drafts, review and merge skip drafts, and the card is not
    pickable. Without a signal it sat unnoticed (atc PR #29, control C30)."""
    status = {c["ref"]: c["status"] for c in cards}
    coder_key = login_key(coder_bot)
    out: dict[str, str] = {}
    for repo, rows in sorted((rows_by_repo or {}).items()):
        if not isinstance(rows, list):
            continue
        for row in rows:
            p = pr_from_open_row(repo, row)
            if (
                p is None
                or p["state"] != "OPEN"
                or not p["is_draft"]
                or AUTOP_LABEL not in p["labels"]
                or (p["author_is_bot"] and login_key(p["author"]) == coder_key)
            ):
                continue
            branch = _ISSUE_BRANCH.fullmatch(p["head"])
            card = f"{repo}#{branch[1]}" if branch else ""
            if card and status.get(card) == "Ready for Review":
                out[f"{repo}#{p['number']}"] = card
    return out


ORPHANED_DRAFT_POLICY = "orphaned-coder-draft"


def orphaned_coder_drafts(
    rows_by_repo: dict | None, cards: list[dict], *, coder_bot: str
) -> dict[str, list[str]]:
    """{PR ref: its linked issue refs} for each open, unheld Autop draft whose
    every closing-referenced issue is a board card known to be CLOSED with
    no other linked PR merged.

    runner#15: a draft kept from a held implement outlived its issue, which a
    person closed. The stranded-draft pass queued a pre-review every sweep and
    the builder refused it on the closed issue's hold, silently and forever.
    Only proof counts: an issue missing from the board, or any linked issue
    still open, leaves the draft to the ordinary passes.

    An issue a sibling PR closed by merging was completed, not abandoned
    (mail-mcp#82: a person's #78 closed #74 while Autop's implement
    ran). The draft that arrives afterwards still carries work, so it gets the
    ordinary pre-review and review; the reviewer judges whether it adds
    anything."""
    by_ref = {c["ref"]: c for c in cards}
    coder_key = login_key(coder_bot)
    out: dict[str, list[str]] = {}
    for repo, rows in sorted((rows_by_repo or {}).items()):
        if not isinstance(rows, list):
            continue
        for row in rows:
            p = pr_from_open_row(repo, row)
            if not is_coder_draft(p, coder_key=coder_key):
                continue
            if any(h in p["labels"] for h in HOLD_LABELS):
                continue
            refs = [f"{repo}#{n}" for n in rc.closing_refs(p["body"], p["head"], repo)]
            linked = [by_ref.get(ref) for ref in refs]
            if refs and all(
                c is not None
                and c["state"] == "CLOSED"
                and not _closed_by_sibling_merge(c, repo, p["number"])
                for c in linked
            ):
                out[f"{repo}#{p['number']}"] = refs
    return out


def _closed_by_sibling_merge(card: dict, repo: str, number: int) -> bool:
    return any(
        pr["state"] == "MERGED" and (pr["repo"], pr["number"]) != (repo, number)
        for pr in card["prs"]
    )


def orphaned_draft_reason(pr: int, refs: list[str]) -> str:
    issues_text = ", ".join(refs)
    verb = "is" if len(refs) == 1 else "are"
    return (
        f"Autop draft PR #{pr} was opened for {issues_text}, which {verb} closed. "
        "Autop does not pre-review or publish a draft whose work item is closed. "
        "Link it to an open issue (`Closes #N`) and remove the needs-human "
        "label to resume, or close the PR."
    )


def rule_pre_review_stranded_drafts(
    rows_by_repo: dict | None,
    *,
    now: dt.datetime,
    grace_minutes: int,
    coder_bot: str,
    reported_holds: set[str] | None = None,
    timeout_drafts: set[tuple[str, int]] | None = None,
    orphaned: dict[str, list[str]] | None = None,
) -> list[tuple]:
    out = []
    reported_holds = reported_holds or set()
    orphaned = orphaned or {}
    timeout_drafts = timeout_drafts or set()
    coder_key = login_key(coder_bot)
    for repo, rows in sorted((rows_by_repo or {}).items()):
        if not isinstance(rows, list):
            continue
        for row in rows:
            p = pr_from_open_row(repo, row)
            if not is_coder_draft(p, coder_key=coder_key):
                continue
            if (repo.lower(), p["number"]) in timeout_drafts:
                # eef7e7b: the issue-level hold is deliberately not copied to
                # the PR; the verified timeout hand-off is the narrow
                # exception that keeps generic recovery from publishing it.
                continue
            ref = f"{repo}#{p['number']}"
            if ref in orphaned:
                # Its issue is closed: escalated once, never pre-reviewed.
                out.append(("escalate_orphan_draft", repo, p["number"], orphaned[ref]))
                continue
            held = next((h for h in HOLD_LABELS if h in p["labels"]), "")
            if held:
                if ref not in reported_holds:
                    out.append(("note", f"{ref}: {held} label"))
                continue
            try:
                created = dt.datetime.strptime(
                    p["created_at"], "%Y-%m-%dT%H:%M:%SZ"
                ).replace(tzinfo=dt.UTC)
            except ValueError:
                continue
            if (now - created).total_seconds() < grace_minutes * 60:
                continue
            out.append(("pre_review", repo, p["number"]))
    return out


def epic_branch_sources(
    cards: list[dict], epic_ref: str
) -> tuple[str | None, set[str]]:
    epic = next((c for c in cards if c["ref"] == epic_ref), None)
    body = epic.get("body") if epic else ""
    match = INTEGRATION_BRANCH_RE.search(body) if isinstance(body, str) else None
    bases = {
        p["base"]
        for c in cards
        if c["parent"] == epic_ref
        for p in c["prs"]
        if p["state"] == "MERGED" and p["base"].startswith("epic/")
    }
    return (match.group(1) if match else None), bases


def _owner(repo: str) -> str:
    return str(repo or "").split("/")[0] if "/" in str(repo or "") else ""


def integration_repos(
    body: str, owner: str = "", *, pattern=INTEGRATION_REPOS_RE
) -> list[str] | None:
    """The repositories the epic body's `Integration repositories:` line
    names, in order and once each; None without the line, [] when it names
    nothing readable (an ambiguity the caller escalates). With `owner`, bare
    names (`atc, runner`, also beside `owner/name` ones) are qualified as
    `owner/name`."""
    m = pattern.search(body or "")
    if m is None:
        return None
    listed = _LIST_END_RE.split(m.group(1), maxsplit=1)[0]
    items = [i.strip() for i in _LIST_ITEM_SPLIT_RE.split(listed) if i.strip()]
    bare = [_BARE_ITEM_RE.fullmatch(i) for i in items if "/" not in i]
    # Bare names count only when every slash-free item is one and none is a
    # placeholder: prose ("see below") and "none"/"TBD" never become
    # repositories, so the caller still escalates an unreadable line.
    take_bare = bool(owner) and all(
        b and b.group(1).strip(".").lower() not in _PLACEHOLDER_NAMES for b in bare
    )
    seen: dict[str, str] = {}
    for item in items:
        if "/" not in item:
            b = _BARE_ITEM_RE.fullmatch(item) if take_bare else None
            if b:
                name = f"{owner}/{b.group(1).strip('.')}"
                seen.setdefault(name.lower(), name)
            continue
        for name in _REPO_NAME_RE.findall(item):
            name = name.strip(".")
            if (
                name.count("/") == 1
                and all(name.split("/"))
                and name.lower() not in _PLACEHOLDER_NAMES
            ):
                seen.setdefault(name.lower(), name)
    return list(seen.values())


def direct_repos(body: str, owner: str = "") -> list[str] | None:
    return integration_repos(body, owner, pattern=DIRECT_REPOS_RE)


def single_repo_release(epic: dict, subs: list[dict], branch: str) -> bool:
    """Today's single-repo epic: its `Integration repositories:` line, if
    any, names only its own repository, and every merged child PR into
    `branch` is in it. Anything else is a coordinated multi-repository
    release (spec 012) whose members the sweep resolves from GitHub."""
    own = epic["repo"].lower()
    if direct_repos(epic.get("body") or "", _owner(epic["repo"])):
        return False
    listed = integration_repos(epic.get("body") or "", _owner(epic["repo"]))
    if listed is not None and [x.lower() for x in listed] != [own]:
        return False
    return all(
        (p.get("repo") or epic["repo"]).lower() == own
        for s in subs
        for p in s["prs"]
        if p["state"] == "MERGED" and p["base"] == branch
    )


def deploy_time_subs(
    cards: list[dict],
    epic: dict,
    *,
    blockers: dict | None,
    human_tasks: set[str] | frozenset[str],
) -> list[str]:
    """The epic's open sub-issues that may stay open past its finalize: on
    the board, open, and also an open known `human-task` blocker of the epic
    itself (mail-web#1388, 2026-10-21: a production migration filed as
    a sub-issue kept the release PR from ever opening). Only a blocker of
    the epic is exempt, because only those reach the deploy gate
    (`deploy_gate.open_refs`); a human-task sub that is not one still holds
    the finalize — nothing else would hold the merge on it."""
    open_blk = {r.lower() for r in (blockers or {}).get(epic["ref"]) or ()}
    tasks = {r.lower() for r in human_tasks}
    return [
        s["ref"]
        for s in cards
        if s.get("parent") == epic["ref"]
        and s["state"] == "OPEN"
        and s["ref"].lower() in open_blk
        and s["ref"].lower() in tasks
    ]


def rule_finalize_epic(
    cards: list[dict],
    *,
    blockers: dict | None = None,
    human_tasks: set[str] | frozenset[str] = frozenset(),
) -> list[tuple]:
    """Spec 300 with D94's narrower rule: open `human-task` blockers alone
    (deploy-time steps) no longer defer the final PR — it opens and carries
    the deploy gate (`deploy_gate`). Any other open blocker, or one whose
    labels are unknown, defers it as before. C16 removes the direct-to-main
    close shortcut: historical child merges cannot replace an epic release.

    Spec 012: an epic that is not a single-repo release
    (`single_repo_release`) yields `epic_release`, the coordinated release
    the sweep plans (`epic_release`). A `needs-human` epic is held there and
    nothing is posted again until a person removes the label.

    An open sub-issue holds the finalize unless it is a deploy-time step
    (`deploy_time_subs`): then the gate holds the merge instead."""
    out = []
    open_heads = {p["head"] for c in cards for p in c["prs"] if p["state"] == "OPEN"}
    for c in cards:
        if c["state"] != "OPEN" or not c["subs_total"]:
            continue
        open_subs = c["subs_total"] - c["subs_closed"]
        exempt = deploy_time_subs(cards, c, blockers=blockers, human_tasks=human_tasks)
        direct = direct_repos(c.get("body") or "", _owner(c["repo"])) or ()
        direct_names = {name.casefold() for name in direct}
        subs = [s for s in cards if s.get("parent") == c["ref"]]
        waiting = [
            s
            for s in subs
            if s["state"] == "OPEN"
            and "human-task" not in s["labels"]
            and s["repo"].casefold() in direct_names
            and any(
                p["state"] == "OPEN"
                and not p["is_draft"]
                and not str(p.get("base") or "").startswith("epic/")
                for p in s["prs"]
            )
        ]
        if open_subs and len(exempt) + len(waiting) != open_subs:
            continue
        if "human-task" in c["labels"]:
            # 5484f86 (#433): a person owns a human-task epic end to end,
            # including its final epic→main PR; the plane never opens it.
            out.append(("note", f"{c['ref']}: human-task epic — skipped finalize"))
            continue
        if any(p["state"] == "OPEN" for p in c["prs"]):
            continue  # the finalizing PR is already open
        epic_ref = c["ref"]
        if not c.get("prs_complete", True) or any(
            not s.get("prs_complete", True) for s in subs
        ):
            out.append(
                ("note", f"{epic_ref}: linked-PR list truncated — skipped finalize")
            )
            continue
        open_blk = (blockers or {}).get(epic_ref) or ()
        deferring = [ref for ref in open_blk if ref not in human_tasks]
        if deferring:
            out.append(
                (
                    "note",
                    f"{epic_ref}: finalize deferred — open blockers: {', '.join(deferring)}",
                )
            )
            continue
        sub_prs = [p for s in subs for p in s["prs"]]
        body_branch, bases = epic_branch_sources(cards, epic_ref)
        branch = body_branch or (next(iter(bases)) if len(bases) == 1 else None)
        if branch is not None and branch in open_heads:
            continue
        if body_branch and bases and bases != {body_branch}:
            out.append(
                (
                    "note",
                    f"{epic_ref}: Integration branch line ({body_branch}) disagrees "
                    f"with merged sub-PR base(s) ({', '.join(sorted(bases))}) — "
                    "skipped finalize",
                )
            )
            continue
        if branch is None:
            if any(p["state"] == "OPEN" for p in sub_prs):
                out.append(
                    (
                        "note",
                        f"{epic_ref}: cannot derive epic branch — skipped finalize",
                    )
                )
            else:
                out.append(
                    (
                        "note",
                        f"{epic_ref}: no `Integration branch:` line and no merged "
                        "epic/* sub-PR — skipped finalize",
                    )
                )
            continue
        if direct:
            if HOLD_LABELS[0] in c["labels"]:
                out.append(("note", f"{epic_ref}: needs-human — epic release held"))
            else:
                out.append(
                    ("epic_release", c["repo"], c["number"], branch, c["card_id"])
                )
        elif single_repo_release(c, subs, branch):
            out.append(("epic_finalize", c["repo"], c["number"], branch, c["card_id"]))
        elif HOLD_LABELS[0] in c["labels"]:
            out.append(("note", f"{epic_ref}: needs-human — epic release held"))
        else:
            out.append(("epic_release", c["repo"], c["number"], branch, c["card_id"]))
    return out


# ── the pick ─────────────────────────────────────────────────────────────────


def skip_reason(c: dict, working: set[str], blockers: dict) -> str | None:
    if c["state"] != "OPEN":
        return f"issue is {c['state']}"
    if QUESTION_LABEL in c["labels"]:
        return f"{QUESTION_LABEL} label"
    if held := next((h for h in HOLD_LABELS if h in c["labels"]), ""):
        return f"{held} label"
    for p in c.get("prs") or ():
        # A PR-scoped hand-off (e.g. the pre-review per-head cap) labels only
        # the PR; re-picking its In Progress issue re-ran implement, which
        # re-published the same draft every sweep (atc#33).
        if p.get("state") == "OPEN" and (
            held := next((h for h in HOLD_LABELS if h in p.get("labels", ())), "")
        ):
            return f"linked PR #{p['number']} has the {held} label"
    if "human-task" in c["labels"]:
        return "human-task label"
    if c.get("parent") and "human-task" in c.get("parent_labels", ()):
        # 5484f86 (#433): the label on the epic covers every sub-issue — a
        # person owns the whole arc. Missing parent data keeps today's pick.
        return f"parent epic {c['parent']} labeled human-task"
    if (
        RETRO_LABEL in c["labels"]
        and c["status"] == "Todo"
        and priority_label(c) not in PRIORITIES
    ):
        # The plane files proposals with `autop` and no priority, and the
        # board add (spec 033 US7) puts them in Todo; as in the core, where
        # they stayed off the board, one waits for a person's triage: a
        # P0-P3 label.
        return f"{RETRO_LABEL} awaiting triage (no priority label)"
    if EPIC_LABEL in c["labels"]:
        return f"epic container ({EPIC_LABEL} label)"
    if c["subs_total"]:
        return f"epic container ({c['subs_total']} sub-issues)"
    if c["ref"] in working:
        return "already being worked (lock held)"
    if refs := blockers.get(c["ref"]):
        return f"open blockers: {', '.join(refs)}"
    if c["status"] not in ("Todo", "In Progress"):
        return f"status {c['status']} is not pickable"
    if AUTOP_LABEL not in c["labels"]:
        # The label is the opt-in, not the board column: a person's own card
        # dragged to Todo stayed theirs (example-co/support-manual#11). Checked
        # last so a held or blocked card keeps its more specific reason.
        return f"no {AUTOP_LABEL} label"
    return None


def start_order(
    cards: list[dict], subset: list[dict], blockers: dict | None = None
) -> list[dict]:
    """`subset` in the order the sweep starts cards: P0→P3 with priority
    inherited by blockers (over the whole board `cards`), dependency roots
    first, then board order. The one ordering of the pick and of the queue
    view (core c81652d), so the two can never disagree."""
    blockers = blockers or {}
    by_ref = {c["ref"]: c for c in cards}
    roots = frozenset(b for refs in blockers.values() for b in refs if b in by_ref)
    rank = {ref: priority_rank(c) for ref, c in by_ref.items()}
    for _ in range(len(cards)):
        changed = False
        for dependent, refs in blockers.items():
            dependent_rank = rank.get(dependent, len(PRIORITIES))
            for blocker in refs:
                if blocker in rank and dependent_rank < rank[blocker]:
                    rank[blocker] = dependent_rank
                    changed = True
        if not changed:
            break
    return sorted(
        subset,
        key=lambda c: (
            rank.get(c["ref"], priority_rank(c)),
            *priority_key(c, roots)[1:],
        ),
    )


def pick_with_trace(
    cards: list[dict], *, working: set[str], slots: int, blockers: dict | None = None
) -> tuple[list, int, list[dict[str, Any]]]:
    """(picks, todo_left, trace): `start_order`; `slots` cap. Picked and
    deferred rows name their epic (core c81652d) for the queue view."""
    blockers = blockers or {}
    pickable, trace = [], []
    for c in cards:
        reason = skip_reason(c, working, blockers)
        if reason:
            trace.append(
                {
                    "ref": c["ref"],
                    "status": c["status"],
                    "priority": priority_label(c),
                    "decision": "skipped",
                    "reason": reason,
                }
            )
        else:
            pickable.append(c)
    pickable = start_order(cards, pickable, blockers)
    chosen = pickable[: max(0, slots)]
    for i, c in enumerate(chosen):
        trace.append(
            {
                "ref": c["ref"],
                "status": c["status"],
                "priority": priority_label(c),
                "epic": c["parent"],
                "decision": "picked",
                "reason": f"picked ({priority_label(c)}, slot {i + 1} of {max(0, slots)})",
            }
        )
    for c in pickable[len(chosen) :]:
        trace.append(
            {
                "ref": c["ref"],
                "status": c["status"],
                "priority": priority_label(c),
                "epic": c["parent"],
                "decision": "deferred",
                "reason": "no free agent slot",
            }
        )
    picks = [
        ("pick", c["repo"], c["number"], priority_label(c), c["parent"], c["card_id"])
        for c in chosen
    ]
    return picks, len(pickable) - len(chosen), trace
