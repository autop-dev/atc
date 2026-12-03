"""The post-release pending gate of a filed follow-up task (control spec 023,
US6).

A `file_epic_human_followup` row that saved its issue number (or whose
failed filing's hand-off found the issue by its marker and recorded it there,
`human_followup_task._record`) holds the task Blocked until every exact
release PR it recorded proves merged into its recorded base: that row, not
the issue's `post-release-pending` label, body marker, epic state or native
blocker, is the gate (FR-007), so a person editing any of them never
releases the task early.

* `load`: the project's pending tasks, workspace-scoped, from the filing
  rows; a task stops pending once a release action of its identity is done.
  One that failed or was skipped for good keeps it held, and the next sweep
  plans a fresh release once the PRs prove merged again, at most
  `MAX_RELEASES` in all (each with the outbox's own attempt cap): past that
  the task stays held with one sweep note for an operator.
* `plan` (the sweep, before its rules): the pending refs, which
  `boardrules.rule_unblock` and its freeform scan skip; for each open task
  not yet released, a live re-read of every recorded PR (cached per sweep).
  Proof is `merged` with a `merged_at`, on the same repository and the
  recorded base; a new head SHA on that same PR is a routine repair and
  fine. An unreadable, retargeted, unmerged or closed-unmerged PR, or a
  record without PRs, holds the task with one bounded sweep note. Proof
  plans one `human_followup_release` per identity and generation
  (workspace-scoped dedup key): a merged PR's state and base never change
  again. A pending task a person dragged to Todo is never picked
  (`PICK_HOLD`, the sweep).
* `release` (the outbox): a closed task is left closed; otherwise, under the
  action's live claim, the pending label is removed and the card moved to
  Todo only from Blocked. Never best effort: a failure retries
  (`RETRYABLE` in `atc.actions`).
"""

from __future__ import annotations

import dataclasses
from typing import Any

from atc import human_followup_task as task
from atc.flows import human_followup_results as results
from atc.github import board, issues, pulls
from atc.github.client import GitHubError
from atc.redact import redact_text
from atc.store import actions as store

ACTION = "human_followup_release"
NOTE_MAX = 300
PICK_HOLD = "post-release PRs not proven merged"
MAX_RELEASES = 3  # release generations per identity; each retries in the outbox


@dataclasses.dataclass(frozen=True)
class Pending:
    ref: str
    repo_id: int
    number: int
    identity: str
    releases: tuple[dict[str, Any], ...]
    release: str | None  # the latest release action's state, if any
    tries: int  # release actions planned so far (the next one's generation)
    filing: bool  # the filing row still runs: it would re-hold the task


def dedup(project_id: str, identity: str, tries: int = 0) -> str:
    key = f"human-followup-release:{project_id}:{identity}"
    return f"{key}:retry-{tries}" if tries else key


def load(conn: Any, workspace_id: str, project_id: str) -> list[Pending]:
    """Every filed follow-up task of the project not yet released, one per
    ref (the oldest filing row of a duplicated identity wins)."""
    rows = conn.execute(
        """
        SELECT f.payload, f.result->>'issue' AS issue, f.repo_id, r.full_name,
               f.state,
               rel.state AS release, rel.tries
        FROM plane_actions f
        JOIN projects p ON p.workspace_id = f.workspace_id AND p.id = f.project_id
        JOIN github_repos r ON r.id = f.repo_id AND r.account_id = p.account_id
        LEFT JOIN LATERAL (
            SELECT (array_agg(x.state ORDER BY x.state = 'done' DESC, x.id DESC))[1]
                       AS state,
                   count(*) AS tries
            FROM plane_actions x
            WHERE x.workspace_id = f.workspace_id AND x.project_id = f.project_id
              AND x.kind = %s AND x.payload->>'identity' = f.payload->>'identity'
        ) rel ON true
        WHERE f.workspace_id = %s AND f.project_id = %s AND f.kind = %s
          AND f.result->>'issue' ~ '^[0-9]+$'
        ORDER BY f.id
        """,
        (ACTION, workspace_id, project_id, results.ACTION),
    ).fetchall()
    out: dict[str, Pending] = {}
    seen: set[str] = set()
    for r in rows:
        payload = r["payload"] or {}
        ref = f"{r['full_name']}#{int(r['issue'])}"
        if ref.lower() in seen:
            continue  # a released ref is never held again by a later row
        seen.add(ref.lower())
        # Released once a release is done. One that failed or was skipped
        # for good left the label or Status unfinished: still held, so the
        # sweep re-plans it rather than any ordinary unblock (FR-007).
        if r["release"] == "done":
            continue
        out[ref.lower()] = Pending(
            ref=ref,
            repo_id=int(r["repo_id"]),
            number=int(r["issue"]),
            identity=str(payload.get("identity") or ""),
            releases=tuple(
                x for x in payload.get("releases") or () if isinstance(x, dict)
            ),
            release=r["release"],
            tries=int(r["tries"] or 0),
            filing=r["state"] in ("pending", "running"),
        )
    return list(out.values())


def proof(
    gh: Any, token: str, releases: tuple, covered: dict, cache: dict
) -> str | None:
    """None when every recorded PR merged into its recorded base; else why
    not, for the operator."""
    if not releases:
        return "no release pull request is recorded"
    for r in releases:
        repo, number, base = str(r.get("repo") or ""), r.get("number"), r.get("base")
        name = f"{repo}#{number}"
        target = covered.get(repo.lower())
        if target is None or not str(number).isdigit() or not base:
            return f"{name} is not a recorded project pull request"
        key = (repo.lower(), int(number))
        if key not in cache:
            try:
                cache[key] = pulls.pull(gh, token, target[1], int(number))
            except (GitHubError, ValueError) as exc:
                cache[key] = f"{name} is unreadable ({exc})"
        pull = cache[key]
        if isinstance(pull, str):
            return pull
        if not isinstance(pull, dict):
            return f"{name} is unreadable (not a pull request)"
        b = pull.get("base") if isinstance(pull.get("base"), dict) else {}
        into = str(((b.get("repo") or {}).get("full_name")) or "")
        if into.lower() != repo.lower() or b.get("ref") != base:
            return f"{name} targets {into}:{b.get('ref')}, not the recorded {base}"
        if pull.get("merged") is not True or not pull.get("merged_at"):
            if pull.get("state") == "closed":
                return f"{name} was closed without merge"
            return f"{name} has not merged yet"
    return None


def plan(sweep: Any, cards: dict[str, dict]) -> set[str]:
    """The pending refs (lowercase) the ordinary unblock must skip; plans
    the release of each open task whose PRs all proved merged."""
    db, project = sweep.svc.database(), sweep.project
    ws, pid = project.workspace_id, project.id
    with db.transaction() as conn:
        pending = load(conn, ws, pid)
        covered = results.covered(conn, ws, pid)
    by_ref = {ref.lower(): c for ref, c in cards.items()}
    held: set[str] = set()
    cache: dict = {}
    for p in pending:
        held.add(p.ref.lower())
        card = by_ref.get(p.ref.lower())
        running = p.release in ("pending", "running")
        if running or p.filing or (card and card.get("state") == "CLOSED"):
            continue  # in flight, still filing, or closed: never reopened
        if p.tries >= MAX_RELEASES:
            sweep.notes.append(
                f"{p.ref}: post-release follow-up held Blocked: {p.tries} "
                "releases failed — an operator must finish the release"
            )
            continue
        why = proof(sweep.svc.github, sweep.token, p.releases, covered, cache)
        if why is not None:
            note = redact_text(" ".join(why.split()), max_len=NOTE_MAX)
            sweep.notes.append(f"{p.ref}: post-release follow-up held Blocked: {note}")
            continue
        key = dedup(pid, p.identity, p.tries)
        with db.transaction() as conn:
            added = store.plan(
                conn,
                ws,
                pid,
                key,
                [
                    store.Planned(
                        kind=ACTION,
                        dedup=key,
                        repo_id=p.repo_id,
                        number=p.number,
                        payload={"identity": p.identity, "releases": list(p.releases)},
                    )
                ],
            )
        if added:
            again = " again after a failed release" if p.tries else ""
            sweep.notes.append(
                f"{p.ref}: every release PR merged — release planned{again}"
            )
    return held


def holds(conn: Any, workspace_id: str, project_id: str, ref: str) -> bool:
    """Whether `ref` is a pending follow-up: no path but the gate releases
    it (the webhook's freeform release included)."""
    return any(
        p.ref.lower() == ref.lower() for p in load(conn, workspace_id, project_id)
    )


def release(ctx: Any, a: store.Action) -> dict[str, Any]:
    """`human_followup_release`: drop the pending label and move the card
    Blocked → Todo, once; a closed task stays closed."""
    gh, token, db = ctx.svc.github, ctx.token, ctx.svc.database()
    current = issues.issue(gh, token, ctx.repo, int(a.number))
    if current.get("state") == "closed":
        return {"note": "closed task: left closed"}
    if task.PENDING in issues.label_names(current):
        task._fence(db, a)
        issues.remove_label(gh, token, ctx.repo, int(a.number), task.PENDING)
    cards, _ = board.items(gh, token, ctx.org, ctx.board_number)
    card = board.card_for(cards, ctx.repo, int(a.number))
    if card is None:
        return {"note": "pending label removed; no board card"}
    if card.get("status") != "Blocked":
        return {"note": f"card left in {card.get('status')!r}"}
    meta = board.meta(gh, token, ctx.org, ctx.board_number)
    task._fence(db, a)  # a late Status write could undo a person's move
    board.set_status(gh, token, meta, card["card_id"], "Todo")
    return {"note": "card → Todo"}
