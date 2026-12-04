"""One standalone human task per post-release follow-up (control spec 023,
US5): the `file_epic_human_followup` action planned by
`flows.human_followup_results`.

As `atc.incident_task`, the issue is found again by a hidden marker of this
plane's bot — here derived from the stable epic/action identity, never a run
— and an unreadable lookup is never permission to create one. Differences:

* the lookup lists *all-state* issues, whatever their labels (a person may
  strip `human-task` before closing): a closed match is the identity done,
  never reopened or filed again; several open matches resolve to the oldest;
  an issue whose author or body the listing omits fails the lookup;
* every write runs only under the action's live claim, re-checked right
  before it (`_fence`; the create only with enough lease left for its POST
  to land before another executor may reclaim the row and search), and the
  issue number is saved on the row (`save_progress`) before any later
  write, so a retry re-reads that issue instead of searching;
* then, each retry re-proves and repairs what is missing: the body's
  `Blocked-by:` epic line and pending marker (an issue detail without its
  body fails the attempt), the `human-task`, `autop` and
  `post-release-pending` labels, the native blocked-by link to the epic
  (re-read every attempt) and the board card in Status Blocked. None of
  these is best effort: a failure retries on the outbox's bounded schedule
  (`RETRYABLE` in `atc.actions`);
* a foreign target or epic, a repository the ATC App does not cover, or a
  retry budget used up fails closed — no new issue — and hands off visibly,
  plus the row's error: one `UNFILED` action on the epic per identity
  (`hand_off`), also when the claim sweep fails a row whose last claim
  lapsed. Under its own claim it reconciles first — the saved issue, else
  the marker lookup, since a create may have landed unsaved — records a
  found issue on the failed filing row (`_record`: that row is the pending
  gate, FR-007) and comments once: complete that issue, or file it
  (`unfiled`).

The issue is standalone: never a sub-issue of the epic. Its body is the
proposal's own steps and exact citation (both already redacted and validated
against the frozen bundle), neutralised against mentions, and the exact
release PR links; it carries no credential or transcript.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from atc.flows import human_followup_results as results
from atc.github import board, issues
from atc.github.client import GitHubError, GitHubUnavailable
from atc.redact import redact_text
from atc.store import actions as store
from atc.store import intake

ACTION = results.ACTION
UNFILED = "human_followup_unfiled"
PENDING = "post-release-pending"
LABELS = (
    ("human-task", "d93f0b", "Work only a human can do"),
    ("autop", "1d76db", "Worked by Autop / eligible for CI auto-fix"),
    (PENDING, "fbca04", "Held Blocked until every release PR merged"),
)
PENDING_MARKER = "<!-- autop:post-release-pending -->"
HAND_OFF = "<!-- autop-human-followup-unfiled:"
_IDENTITY = re.compile(r"[0-9a-f]{32}")
_REF = re.compile(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([0-9]+)")
_HOLD_LINE = re.compile(r"^(\s*blocked)([- ]by:)", re.IGNORECASE | re.MULTILINE)
_ZWSP = "\u200b"
# Lease a create must still have: more than its POST can take to land (the
# client's 20 s pool, connect and write timeouts, then GitHub's own), so an
# executor reclaiming the row after the lease never looks for the issue
# before it exists and files a second one (SC-002).
CREATE_LEASE_LEFT_SECONDS = 120


class _Lapsed(GitHubUnavailable):
    """The claim lapsed (or too little of it is left) before a write: back to
    the outbox's retry, which records nothing if another executor holds the
    row now."""

    def __init__(self, what: str = "lapsed") -> None:
        RuntimeError.__init__(self, f"the action's claim {what} before a write")
        self.status = 0


def marker(identity: str) -> str:
    return f"<!-- autop:post-release-followup:{identity} -->"


def _text(value: Any, cap: int) -> str:
    """Model-chosen text into an issue: redacted, bounded, no `@` ping, no
    forged plane marker and no `Blocked-by:` hold line of its own."""
    text = redact_text(str(value or ""), max_len=cap)
    # Every break `str.splitlines` (the `Blocked-by:` parser) knows is `\n`.
    text = "\n".join(text.splitlines())
    text = text.replace("<!--", f"<!{_ZWSP}--").replace("@", f"@{_ZWSP}")
    return _HOLD_LINE.sub(rf"\1{_ZWSP}\2", text)


def blocked_line(epic: str) -> str:
    return f"Blocked-by: {epic}"


def _has_line(text: str, line: str) -> bool:
    return re.search(rf"^{re.escape(line)}\s*$", text, re.MULTILINE) is not None


def render(p: dict[str, Any]) -> str:
    quote = "\n".join(f"> {line}" for line in _text(p["quote"], 400).splitlines())
    prs = "\n".join(
        f"- https://github.com/{r['repo']}/pull/{int(r['number'])} "
        f"(into `{r.get('base') or '?'}`)"
        for r in p.get("releases") or []
    )
    return (
        f"{marker(p['identity'])}\n"
        "Post-release human follow-up of epic "
        f"{p['epic']}, found by Autop in its release notes.\n\n"
        f"## Steps\n\n{_text(p['steps'], 1_200)}\n\n"
        f"## Evidence\n\nSource `{_text(p['source_id'], 160)}`:\n\n{quote}\n\n"
        f"## Release pull requests\n\n{prs or '- none recorded'}\n\n"
        "This task stays Blocked until every release pull request above has "
        "merged; do it after the release.\n\n"
        f"{blocked_line(p['epic'])}\n\n{PENDING_MARKER}\n"
    )


def find(ctx, repo: str, identity: str) -> dict[str, Any] | None:
    """This bot's issue carrying the identity's marker, in any state and
    with any labels: a closed one first (done), else the oldest open one. A
    failed listing, or an issue whose author or body it omits, raises: never
    a create on an unreadable lookup."""
    mark = marker(identity)
    what = "GET /repos/{repo}/issues?state=all"
    found = []
    for item in ctx.svc.github.paginate_list(
        f"/repos/{repo}/issues",
        bearer=ctx.token_for_repo(repo),
        what=what,
        params={"state": "all"},
    ):
        if isinstance(item, dict) and "pull_request" in item:
            continue
        user = item.get("user") if isinstance(item, dict) else None
        login = user.get("login") if isinstance(user, dict) else None
        if (
            not isinstance(login, str)
            or not login
            or "body" not in item
            or not str(item.get("number") or "").isdigit()
        ):
            # Its identity is unknown: it may be this very task.
            raise GitHubError(200, f"{what} (an issue without author or body)")
        if mark in str(item["body"] or "") and login.lower() == ctx.bot.lower():
            found.append(item)
    closed = [i for i in found if i.get("state") == "closed"]
    return min(closed or found, key=lambda i: int(i["number"]), default=None)


def hand_off(a: store.Action) -> Callable[[Any], Any] | None:
    """`finish`'s (and the claim sweep's) hand-off of a filing that failed
    for good: one reconciling `UNFILED` action on the epic per identity,
    when the epic is still in the project. None for any other kind."""
    if a.kind != ACTION:
        return None

    def planned(conn: Any) -> tuple[str, list[store.Planned]] | None:
        row = conn.execute(
            "SELECT result->>'issue' AS issue FROM plane_actions "
            "WHERE id = %s AND workspace_id = %s",
            (a.id, a.workspace_id),
        ).fetchone()
        filed = str((row or {}).get("issue") or "")
        m = _REF.fullmatch(str(a.payload.get("epic") or ""))
        ident = str(a.payload.get("identity") or "")[:32]
        target = m and results.covered(conn, a.workspace_id, a.project_id).get(
            m.group(1).lower()
        )
        if not target:
            return None
        key = f"human-followup-unfiled:{a.project_id}:{ident}"
        return key, [
            store.Planned(
                kind=UNFILED,
                dedup=key,
                repo_id=target[0],
                number=int(m.group(2)),
                payload={
                    "token": f"{HAND_OFF}{ident} -->",
                    "identity": ident,
                    "title": _text(a.payload.get("title"), 120).replace("`", "'"),
                    "repo": str(a.payload.get("repo") or ""),
                    "issue": int(filed) if filed.isdigit() else None,
                },
            )
        ]

    return planned


def _filed(ctx, a: store.Action) -> tuple[bool, int | None]:
    """Whether it is known which task issue a failed filing left behind, and
    its number: the saved one, else found by its marker (a create can land
    without its number saved: an answer lost, or the claim lapsed before the
    save)."""
    p = a.payload
    if p.get("issue") is not None:
        return True, int(p["issue"])
    repo, identity = str(p.get("repo") or ""), str(p.get("identity") or "")
    with ctx.svc.database().transaction() as conn:
        covered = results.covered(conn, a.workspace_id, a.project_id)
    if repo.lower() not in covered or not _IDENTITY.fullmatch(identity):
        return False, None
    try:
        found = find(ctx, covered[repo.lower()][1], identity)
    except GitHubError as exc:
        if isinstance(exc, GitHubUnavailable) and a.attempts < store.MAX_ATTEMPTS:
            raise
        return False, None
    return True, int(found["number"]) if found else None


def _record(db: Any, a: store.Action, number: int) -> None:
    """The reconciled issue on the identity's failed filing rows that never
    saved it: `human_followup_gate.load` and retention read the gate there,
    so a create whose number was lost stays pending too (FR-007)."""
    with db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET result = result || jsonb_build_object("
            "'issue', %s::int), updated_at = CURRENT_TIMESTAMP "
            "WHERE workspace_id = %s AND project_id = %s AND kind = %s "
            "AND state = 'failed' AND payload->>'identity' = %s "
            "AND lower(payload->>'repo') = lower(%s) "
            "AND COALESCE(result->>'issue', '') !~ '^[0-9]+$'",
            (
                number,
                a.workspace_id,
                a.project_id,
                ACTION,
                str(a.payload.get("identity") or ""),
                str(a.payload.get("repo") or ""),
            ),
        )


def unfiled(ctx, a: store.Action) -> dict[str, Any]:
    """The terminal hand-off: reconciles what the failed filing did, then
    comments once on the epic, under this action's own claim."""
    p, gh, token = a.payload, ctx.svc.github, ctx.token
    mark = str(p["token"])
    if issues.find_comment(gh, token, ctx.repo, a.number, mark, ctx.bot):
        return {"note": "already posted"}
    title, repo = p.get("title"), p.get("repo")
    known, number = _filed(ctx, a)
    if number is not None:
        _record(ctx.svc.database(), a, number)
    if number is None:
        text = (
            f"Autop could not file the post-release human follow-up `{title}` "
            f"in `{repo}`. Check the plane action's error in the console, then "
            "file it yourself or repair the access."
        )
        if not known:
            text += (
                f" It could not confirm that no `Human task: {title}` issue "
                "exists there: look for one first."
            )
    else:
        text = (
            f"Autop filed the post-release human follow-up `{title}` as "
            f"{repo}#{number} but could not finish its labels, epic dependency "
            "or Blocked board card. Complete them on that issue; do not file "
            "another."
        )
    _fence(ctx.svc.database(), a)
    posted = issues.comment(
        gh, token, ctx.repo, a.number, f"<!-- autop -->\n{text}\n\n{mark}"
    )
    out: dict[str, Any] = {"comment_id": posted.get("id")}
    if number is not None:
        out["issue"] = number
    return out


def _fence(db: Any, a: store.Action, left_seconds: int = 0) -> None:
    """Right before a write: the claim is still the row's live one, with at
    least `left_seconds` of its lease left."""
    if not store.claim_current(db, a, left_seconds=left_seconds):
        raise _Lapsed("lapsed" if not left_seconds else "is too near its end")


def _scope(ctx, a: store.Action) -> tuple[str, int]:
    """The epic's repository and number, after re-checking the target is the
    row's covered project repository and the epic is in the project."""
    from atc.actions import _Skip

    p = a.payload
    if not _IDENTITY.fullmatch(str(p.get("identity") or "")):
        raise _Skip("not a follow-up identity")
    if not ctx.repo or str(p.get("repo") or "").lower() != ctx.repo.lower():
        raise _Skip("the target repository is not the action's")
    m = _REF.fullmatch(str(p.get("epic") or ""))
    with ctx.svc.database().transaction() as conn:
        covered = results.covered(conn, a.workspace_id, a.project_id)
        app = intake.covering_installation(conn, "atc", int(a.repo_id))
    if m is None or m.group(1).lower() not in covered:
        raise _Skip("the epic is not in the project")
    if app != ctx.installation.installation_id:
        raise _Skip("Autop ATC does not cover the target repository")
    return covered[m.group(1).lower()][1], int(m.group(2))


def file(ctx, a: store.Action) -> dict[str, Any]:
    from atc.actions import _Skip

    epic_repo, epic_number = _scope(ctx, a)
    p, gh, token, db = a.payload, ctx.svc.github, ctx.token, ctx.svc.database()

    def fence() -> None:
        _fence(db, a)

    number = a.result.get("issue")
    note = "repaired"
    if number is None:
        found = find(ctx, ctx.repo, p["identity"])
        if found is not None and found.get("state") == "closed":
            return {"issue": int(found["number"]), "note": "closed task: done"}
        if found is None:
            for name, color, description in LABELS:
                issues.ensure_label(
                    gh, token, ctx.repo, name, color, description, fence
                )
            _fence(db, a, CREATE_LEASE_LEFT_SECONDS)
            found = issues.create_issue(
                gh,
                token,
                ctx.repo,
                title=f"Human task: {_text(p['title'], 120)}",
                body=render(p),
                labels=[name for name, _, _ in LABELS],
            )
            note = "filed"
        number = int(found["number"])
        if not store.save_progress(db, a, {"issue": number}):
            raise _Lapsed()  # the marker finds this issue again
    current = issues.issue(gh, token, ctx.repo, int(number))
    if current.get("state") == "closed":
        return {"issue": number, "note": "closed task: left closed"}
    if "pull_request" in current:
        raise _Skip(f"#{number} is a pull request")
    if "body" not in current or not isinstance(current["body"], str | None):
        # Read as empty, the repair below would erase the steps and evidence.
        raise GitHubError(200, "GET /repos/{repo}/issues/{number} (without body)")
    text = current["body"] or ""
    missing = [
        line
        for line in (marker(p["identity"]), blocked_line(p["epic"]), PENDING_MARKER)
        if not _has_line(text, line)
    ]
    if missing:
        # A whole-body write replayed late could undo a person's edit.
        _fence(db, a)
        issues.edit_body(
            gh,
            token,
            ctx.repo,
            int(number),
            text.rstrip() + "\n\n" + "\n".join(missing),
        )
    have = issues.label_names(current)
    want = [(n, c, d) for n, c, d in LABELS if n not in have]
    # A label or dependency replayed late could undo a person's removal.
    for name, color, description in want:
        issues.ensure_label(gh, token, ctx.repo, name, color, description, fence)
    if want:
        _fence(db, a)
        issues.add_labels(gh, token, ctx.repo, int(number), [n for n, _, _ in want])
    # Re-read on every attempt: a blocker removed since an earlier write
    # would otherwise stay missing.
    epic = issues.issue(gh, ctx.token_for_repo(epic_repo), epic_repo, epic_number)
    blockers = issues.blocked_by(gh, token, ctx.repo, int(number))
    if not any(int(b.get("id") or 0) == int(epic["id"]) for b in blockers):
        _fence(db, a)
        issues.add_blocked_by(gh, token, ctx.repo, int(number), int(epic["id"]))
    if not a.result.get("dependency"):
        store.save_progress(db, a, {"dependency": True})
    # Re-read on every attempt too: a card removed or moved after an earlier
    # attempt saved it would otherwise stay off Blocked.
    cards, _ = board.items(gh, token, ctx.org, ctx.board_number)
    card = board.card_for(cards, ctx.repo, int(number))
    item = card["card_id"] if card else None
    if card is None or card.get("status") != "Blocked":
        meta = board.meta(gh, token, ctx.org, ctx.board_number)
        # A Status write replayed late could undo a person's move.
        if item is None:
            _fence(db, a)
            item = board.add_issue(
                gh, token, meta["project_id"], str(current["node_id"])
            )
            if not item or item == "None":
                raise board.BoardError("addProjectV2ItemById returned no item")
        _fence(db, a)
        board.set_status(gh, token, meta, item, "Blocked")
    if a.result.get("board") != item:
        store.save_progress(db, a, {"board": item})
    return {"issue": number, "note": note}
