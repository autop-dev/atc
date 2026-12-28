"""Issue/PR writes and reads the plane's own actions use (D31: as Autop ATC).

Replaces the core's `gh issue|pr edit --add-label/--remove-label`, `gh issue
comment`, `gh api repos/…/statuses/{sha}` (gh_status.post_status),
`gh api …/reactions` (gh_status.add_reaction) and `gh issue close`. Every call
takes the installation token of the acting identity; errors carry the path
template only (`GitHubClient`).
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import urllib.parse
from collections.abc import Callable, Iterable
from typing import Any

from atc.github.client import GitHubClient, GitHubError, GitHubUnavailable
from atc.github.dispatch import local
from atc.redact import redact_text

# The core's STATUS_CONTEXT ("Autopilot") and gh_status._CONTEXT_LABEL, named
# for Autop (D35).
STATUS_CONTEXT = "Autop"
_CONTEXT_LABEL = {
    "ci_fix": "ci-fix",
    "address_review": "revise",
    "implement": "implement",
    "pr_review": "review",
}
STATUS_DESCRIPTION_MAX = 140


def status_context(kind: str) -> str:
    return f"{STATUS_CONTEXT} / {_CONTEXT_LABEL.get(kind, kind)}"


@local
def issue(client: GitHubClient, token: str, repo: str, number: int) -> dict[str, Any]:
    """An issue or PR's issue view (labels, state). Raises on any failure: a
    caller that decides from labels must fail closed (the core's strict
    `issue_labels`/`pr_labels`)."""
    return client.request(
        "GET",
        f"/repos/{repo}/issues/{int(number)}",
        what="GET /repos/{repo}/issues/{number}",
        bearer=token,
    ).json()


def timeline(
    client: GitHubClient,
    token: str,
    repo: str,
    number: int,
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    return client.paginate_list(
        f"/repos/{repo}/issues/{int(number)}/timeline",
        bearer=token,
        what="GET /repos/{repo}/issues/{number}/timeline",
        **({"limit": limit} if limit is not None else {}),
    )


def list_path(
    client: GitHubClient, token: str, repo: str, query: str, what: str
) -> list[dict[str, Any]]:
    return client.paginate_list(
        f"/repos/{repo}/issues?{query}",
        bearer=token,
        what=what,
    )


def list_params(
    client: GitHubClient,
    token: str,
    repo: str,
    params: dict[str, Any],
    what: str,
) -> list[dict[str, Any]]:
    return client.paginate_list(
        f"/repos/{repo}/issues",
        params=params,
        bearer=token,
        what=what,
    )


def issues_page(
    client: GitHubClient, token: str, repo: str, params: dict[str, Any]
) -> Any:
    return client.request(
        "GET",
        f"/repos/{repo}/issues",
        what="GET /repos/{repo}/issues",
        bearer=token,
        params=params,
    ).json()


@local
def hold_issue(client: GitHubClient, token: str, path: str) -> Any:
    return client.request(
        "GET",
        "/" + path,
        bearer=token,
        what="GET implementation issue hold",
    ).json()


@local
def hold_dependencies(client: GitHubClient, token: str, path: str, page: int) -> Any:
    return client.request(
        "GET",
        "/" + path,
        bearer=token,
        params={"per_page": 100, "page": page},
        what="GET implementation dependencies",
    ).json()


def label_names(payload: dict[str, Any]) -> set[str]:
    return {
        str(label.get("name"))
        for label in payload.get("labels") or []
        if isinstance(label, dict) and label.get("name")
    }


@local
def add_labels(
    client: GitHubClient, token: str, repo: str, number: int, labels: list[str]
) -> None:
    client.request(
        "POST",
        f"/repos/{repo}/issues/{int(number)}/labels",
        what="POST /repos/{repo}/issues/{number}/labels",
        bearer=token,
        json={"labels": list(labels)},
        ok=(200,),
    )


@local
def remove_label(
    client: GitHubClient, token: str, repo: str, number: int, label: str
) -> None:
    """Idempotent: a label that is already gone is success."""
    try:
        client.request(
            "DELETE",
            f"/repos/{repo}/issues/{int(number)}/labels/"
            f"{urllib.parse.quote(label, safe='')}",
            what="DELETE /repos/{repo}/issues/{number}/labels/{name}",
            bearer=token,
            ok=(200, 204),
        )
    except GitHubError as exc:
        if exc.status != 404:
            raise


@local
def comment(
    client: GitHubClient, token: str, repo: str, number: int, body: str
) -> dict[str, Any]:
    return client.request(
        "POST",
        f"/repos/{repo}/issues/{int(number)}/comments",
        what="POST /repos/{repo}/issues/{number}/comments",
        bearer=token,
        json={"body": body},
        ok=(201,),
    ).json()


def find_comment(
    client: GitHubClient,
    token: str,
    repo: str,
    number: int,
    marker: str,
    author: str,
) -> dict[str, Any] | None:
    """The comment by `author` carrying `marker` — the reconciliation read
    after an interrupted post."""
    for item in _own_comments(client, token, repo, number, author):
        if marker in str(item.get("body") or ""):
            return item
    return None


@local
def _own_comments(
    client: GitHubClient, token: str, repo: str, number: int, author: str
) -> list[dict[str, Any]]:
    who = author.strip().lower()
    return [
        item
        for item in client.paginate_list(
            f"/repos/{repo}/issues/{int(number)}/comments",
            bearer=token,
            what="GET /repos/{repo}/issues/{number}/comments",
        )
        if str((item.get("user") or {}).get("login") or "").strip().lower() == who
    ]


def conversation(
    client: GitHubClient, token: str, repo: str, number: int, limit: int
) -> list[dict[str, Any]] | None:
    """Every conversation comment of an issue or PR, oldest first, as
    `{id, author, bot, url, body}`; None past `limit`. A deleted account's
    null `user` is GitHub's `ghost`; a record without its id or body, or with
    a malformed author, raises: a partial page is never a complete read."""
    what = "GET /repos/{repo}/issues/{number}/comments"
    items = client.paginate_list(
        f"/repos/{repo}/issues/{int(number)}/comments",
        bearer=token,
        what=what,
        limit=limit,
    )
    if len(items) > limit:
        return None
    out = []
    for item in items:
        if not isinstance(item, dict):
            raise GitHubError(200, f"{what} (incomplete)")
        user = item.get("user") if "user" in item else {}
        user = {"login": "ghost"} if user is None else user
        if not isinstance(user, dict):
            raise GitHubError(200, f"{what} (incomplete)")
        cid, body, login = item.get("id"), item.get("body"), user.get("login")
        if type(cid) is not int or not isinstance(body, str) or not login:
            raise GitHubError(200, f"{what} (incomplete)")
        bot = (user.get("type") == "Bot") or str(login).endswith("[bot]")
        url = str(item.get("html_url") or "")
        out.append({"id": cid, "author": login, "bot": bot, "url": url, "body": body})
    return out


def edit_comment(
    client: GitHubClient, token: str, repo: str, comment_id: int, body: str
) -> dict[str, Any]:
    return client.request(
        "PATCH",
        f"/repos/{repo}/issues/comments/{int(comment_id)}",
        what="PATCH /repos/{repo}/issues/comments/{id}",
        bearer=token,
        json={"body": body},
        ok=(200,),
    ).json()


@local
def status_state(
    client: GitHubClient, token: str, repo: str, sha: str, *, context: str
) -> str:
    """The commit's current state for one status context ("" when absent),
    from GitHub's combined view (the latest status per context)."""
    combined = client.request(
        "GET",
        f"/repos/{repo}/commits/{sha}/status",
        what="GET /repos/{repo}/commits/{sha}/status",
        bearer=token,
        params={"per_page": 100},
    ).json()
    for status in combined.get("statuses") or []:
        if isinstance(status, dict) and status.get("context") == context:
            return str(status.get("state") or "")
    return ""


@local
def set_status(
    client: GitHubClient,
    token: str,
    repo: str,
    sha: str,
    *,
    context: str,
    state: str,
    description: str,
) -> None:
    client.request(
        "POST",
        f"/repos/{repo}/statuses/{sha}",
        what="POST /repos/{repo}/statuses/{sha}",
        bearer=token,
        json={
            "state": state,
            "context": context,
            "description": (description or "")[:STATUS_DESCRIPTION_MAX],
        },
        ok=(201,),
    )


def add_reaction(
    client: GitHubClient,
    token: str,
    repo: str,
    comment_id: int,
    comment_kind: str,
    content: str,
) -> None:
    path = (
        f"/repos/{repo}/pulls/comments/{int(comment_id)}/reactions"
        if comment_kind == "review"
        else f"/repos/{repo}/issues/comments/{int(comment_id)}/reactions"
    )
    client.request(
        "POST",
        path,
        what="POST /repos/{repo}/…/comments/{id}/reactions",
        bearer=token,
        json={"content": content},
        ok=(200, 201),
    )


def remove_reaction(
    client: GitHubClient,
    token: str,
    repo: str,
    comment_id: int,
    comment_kind: str,
    content: str,
    *,
    author: str,
) -> bool:
    """Delete `author`'s `content` reaction; False when there is none."""
    base = (
        f"/repos/{repo}/pulls/comments/{int(comment_id)}/reactions"
        if comment_kind == "review"
        else f"/repos/{repo}/issues/comments/{int(comment_id)}/reactions"
    )
    who = author.strip().lower()
    for reaction in client.paginate_list(
        base, bearer=token, what="GET /repos/{repo}/…/comments/{id}/reactions"
    ):
        login = str((reaction.get("user") or {}).get("login") or "").lower()
        if login == who and reaction.get("content") == content:
            client.request(
                "DELETE",
                f"{base}/{int(reaction['id'])}",
                what="DELETE /repos/{repo}/…/reactions/{id}",
                bearer=token,
                ok=(204,),
            )
            return True
    return False


# Spec 011: a human-review request carries one explanation, identified by
# repository/PR, head, canonical reason and normalized recipients.
REQUEST_PREFIX = "<!-- autop-review-request "
REQUEST_MARKER = REQUEST_PREFIX + "{key} -->"
REASON_MAX = 2_000  # the escalation evidence bound
PATHS_MAX = 20  # the review-abort display bound
HOST_MAX = 60_000  # below GitHub's 65,536-character comment body


@dataclasses.dataclass(frozen=True)
class ReviewReason:
    """Why ATC needs a human: `key` is the canonical reason of the
    explanation's identity; `text` and `action` are receiver-owned prose
    (`attached`: the text inside a caller's comment that already states the
    cause); `paths` are verified changed paths, shown escaped."""

    key: str
    text: str
    action: str
    paths: tuple[str, ...] = ()
    attached: str = ""


def restricted_reason(paths: Iterable[str] | None) -> ReviewReason:
    """`None`: the changed-file list was unavailable or possibly truncated."""
    if paths is None:
        return ReviewReason(
            "restricted:files-unavailable",
            "Autop could not read this PR's complete list of changed files, so "
            "it cannot rule out changes to paths that project policy restricts. "
            "Restricted paths always need a human decision, even when automated "
            "review approves.",
            "Check this PR's changes for restricted paths, then approve or "
            "request changes.",
        )
    shown = tuple(sorted(set(paths)))
    return ReviewReason(
        # JSON: no path list can spell another one (a path may hold "\n").
        "restricted:" + json.dumps(shown),
        f"This PR changes {len(shown)} path(s) that project policy restricts. "
        "Restricted paths always need a human decision, even when automated "
        "review approves:",
        "Review the changes to these paths, then approve or request changes.",
        shown,
    )


NEEDS_HUMAN_REASON = ReviewReason(
    "needs-human",
    "This PR carries the `needs-human` label, so project merge policy holds it "
    "for a human decision. Autop has no open escalation recorded for this PR, "
    "so the cause of the hold is not known.",
    "Decide whether it may proceed: review it, approve or request changes, and "
    "remove `needs-human` once the hold is resolved.",
)


def obligatory_reason(approved_head: str = "") -> ReviewReason:
    """`approved_head`: only a verified automated approval of that head."""
    approved = (
        f" Autop Reviewer approved head `{approved_head[:12]}`; that does not "
        "replace this approval."
        if approved_head
        else ""
    )
    return ReviewReason(
        "obligatory",
        "Project policy requires approval of the current head from the "
        "configured reviewers before this PR can merge." + approved,
        "Review the current head, then approve or request changes.",
    )


def round_cap_reason(rounds: int) -> ReviewReason:
    """The pre-review round cap's hand-off (spec 040): its own key, so the
    request's explanation is distinct from a later approval's `obligatory`."""
    return ReviewReason(
        "pre-review-round-cap",
        f"Autop stopped pre-reviewing this PR after {int(rounds)} "
        "review-and-repair rounds without an approval and marked it ready for "
        "review; the latest BLOCKING findings are quoted in Autop's comment "
        "above.",
        "Review the current head, then approve or request changes.",
    )


def escalation_reason(policy: str, reason: str) -> ReviewReason:
    handed = f"Autop handed this PR to a human (policy {_evidence(policy, 100)})"
    return ReviewReason(
        f"escalation:{policy}",
        f"{handed}: {_evidence(reason, REASON_MAX - 300) or 'no reason recorded.'}",
        "Decide how it proceeds: review it and approve or request changes, or "
        "resolve the stated problem and remove `needs-human`.",
        attached=f"{handed}; the reason is stated above.",
    )


def _evidence(text: str, cap: int) -> str:
    """Untrusted escalation evidence as one inline code span, already safe
    and bounded (so the explanation's own `_safe` never cuts it open): no
    link, emphasis, heading or list of it renders in the trusted prose."""
    flat = " ".join(redact_text(text).split()).replace("`", "'")
    return f"`{_safe(flat, cap)}`" if flat else ""


def _safe(text: str, cap: int) -> str:
    # No credential, marker, tag or mention survives into the comment; a cut
    # never leaves half an entity.
    safe = redact_text(text).replace("<", "&lt;").replace("@", "&#64;")
    return safe if len(safe) <= cap else re.sub(r"&[#\w]*$", "", safe[:cap])


def _explanation(
    marker: str, head: str, who: list[str], why: ReviewReason, attached: bool
) -> str:
    names = ", ".join(
        f"`@{''.join(c for c in redact_text(r) if c.isalnum() or c in '-_./[]')}`"
        for r in who
    )
    cause = why.attached if attached and why.attached else why.text
    text, shown = _safe(cause, REASON_MAX - 40), 0
    for path in why.paths[:PATHS_MAX]:
        # The rc.review_path_display escape (valid JSON, no marker or
        # mention) in a code span: no link or emphasis either.
        shown_path = json.dumps(redact_text(path)).replace("`", "\\u0060")
        line = (
            "\n- `"
            + shown_path.replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("@", "\\u0040")
            + "`"
        )
        if len(text) + len(line) > REASON_MAX - 40:
            break
        text, shown = text + line, shown + 1
    if len(why.paths) > shown:
        text += f"\n- … and {len(why.paths) - shown} more"
    return (
        f"{marker}\n### Human review needed\n\n**Review needed from:** {names} · "
        f"**head:** `{head[:12]}`\n\n**Why:** {text}\n\n"
        f"**What to do:** {why.action}"
    )


def _explain(
    client: GitHubClient,
    token: str,
    repo: str,
    number: int,
    marker: str,
    explanation: Callable[[bool], str],
    *,
    author: str,
    attach: str,
) -> None:
    """Reuse this bot's explanation, else append it to this bot's comment
    carrying the `attach` marker, else post it. Another author's copy never
    counts."""
    own = _own_comments(client, token, repo, number, author)
    if any(marker in str(item.get("body") or "") for item in own):
        return
    host = next((c for c in own if attach and attach in str(c.get("body"))), None)
    # Appended: the original and any other handoff's section stay intact;
    # a host near GitHub's body limit gets a standalone explanation instead.
    text = f"{(host or {}).get('body')}\n\n{explanation(True)}"
    if host is None or len(text) > HOST_MAX:
        comment(client, token, repo, number, explanation(False))
        return
    edit_comment(client, token, repo, int(host["id"]), text)


def _request_completed(
    client: GitHubClient,
    token: str,
    repo: str,
    number: int,
    marker: str,
    who: list[str],
    author: str,
) -> bool:
    """Reconcile requests after this head's explanation, even if fulfilled
    or removed since. An explanation alone never proves a request landed."""
    what = "GET /repos/{repo}/issues/{number}/timeline"
    events = client.paginate_list(
        f"/repos/{repo}/issues/{int(number)}/timeline",
        bearer=token,
        what=what,
        limit=3000,
    )
    if len(events) > 3000:
        raise GitHubUnavailable(503, f"{what} (truncated)")
    started = False
    requested = set()
    for event in events:
        if event.get("event") == "commented":
            if str(
                (event.get("user") or {}).get("login") or ""
            ).lower() == author.lower() and marker in str(event.get("body") or ""):
                started = True
        elif (
            started
            and event.get("event") == "review_requested"
            and str((event.get("actor") or {}).get("login") or "").lower()
            == author.lower()
        ):
            user = (event.get("requested_reviewer") or {}).get("login")
            team = (event.get("requested_team") or {}).get("slug")
            if user:
                requested.add(str(user).lower())
            if team:
                requested.add(f"{repo.split('/')[0]}/{team}".lower())
    if not started:
        # A missing anchor is an incomplete reconciliation, not permission
        # to repeat a possibly completed notification.
        raise GitHubUnavailable(503, f"{what} (explanation not visible)")
    return set(who) <= requested


def request_reviewers(
    client: GitHubClient,
    token: str,
    repo: str,
    number: int,
    reviewers: list[str],
    *,
    reason: ReviewReason,
    author: str,
    attach: str = "",
    head: str = "",
    once_per_head: bool = False,
) -> bool:
    """Request humans only on a live open, ready PR; False when deferred.

    Policy and escalation callers can run before the merge draft gate. Read
    again at this shared mutation boundary so none can notify humans early.
    `@login` names a user; `org/team` names a team. The explanation, naming
    `head` (the head the caller's evidence is about; default the live one),
    exists before any reviewer is notified: a failed read or write raises
    first. `once_per_head` also reconciles completed requests from the
    timeline before posting (spec-defect holds, FR-007).
    """
    current = client.request(
        "GET",
        f"/repos/{repo}/pulls/{int(number)}",
        what="GET /repos/{repo}/pulls/{number}",
        bearer=token,
    ).json()
    if current.get("state") != "open" or current.get("draft") is not False:
        return False
    who = sorted({r.strip().removeprefix("@").lower() for r in reviewers} - {""})
    if not who:
        return False
    head = head or str((current.get("head") or {}).get("sha") or "")
    identity = "\0".join([repo.lower(), str(int(number)), head, reason.key, *who])
    marker = REQUEST_MARKER.format(key=hashlib.sha256(identity.encode()).hexdigest())
    _explain(
        client,
        token,
        repo,
        number,
        marker,
        lambda attached: _explanation(marker, head, who, reason, attached),
        author=author,
        attach=attach,
    )
    if once_per_head and _request_completed(
        client, token, repo, number, marker, who, author
    ):
        return True
    users = [r.removeprefix("@") for r in reviewers if "/" not in r]
    teams = [r.removeprefix("@").split("/", 1)[1] for r in reviewers if "/" in r]
    client.request(
        "POST",
        f"/repos/{repo}/pulls/{int(number)}/requested_reviewers",
        what="POST /repos/{repo}/pulls/{number}/requested_reviewers",
        bearer=token,
        json={"reviewers": users, "team_reviewers": teams},
        ok=(201,),
    )
    return True


@local
def close_issue(
    client: GitHubClient, token: str, repo: str, number: int, reason: str = "completed"
) -> None:
    client.request(
        "PATCH",
        f"/repos/{repo}/issues/{int(number)}",
        what="PATCH /repos/{repo}/issues/{number}",
        bearer=token,
        json={"state": "closed", "state_reason": reason},
        ok=(200,),
    )


@local
def ensure_label(
    client: GitHubClient,
    token: str,
    repo: str,
    name: str,
    color: str,
    description: str,
    before_write: Callable[[], None] | None = None,
) -> None:
    """Create a label, or bring an existing one to this color/description.
    `before_write`, when given, runs right before each of the two writes (a
    lease fence: the PATCH follows the POST's 422 answer)."""
    fence = before_write or (lambda: None)
    try:
        fence()
        client.request(
            "POST",
            f"/repos/{repo}/labels",
            what="POST /repos/{repo}/labels",
            bearer=token,
            json={"name": name, "color": color, "description": description},
            ok=(201,),
        )
    except GitHubError as exc:
        if exc.status != 422:  # 422: already exists
            raise
        fence()
        client.request(
            "PATCH",
            f"/repos/{repo}/labels/{urllib.parse.quote(name, safe='')}",
            what="PATCH /repos/{repo}/labels/{name}",
            bearer=token,
            json={"color": color, "description": description},
            ok=(200,),
        )


@local
def create_issue(
    client: GitHubClient,
    token: str,
    repo: str,
    *,
    title: str,
    body: str,
    labels: list[str],
) -> dict[str, Any]:
    return client.request(
        "POST",
        f"/repos/{repo}/issues",
        what="POST /repos/{repo}/issues",
        bearer=token,
        json={"title": title, "body": body, "labels": list(labels)},
        ok=(201,),
    ).json()


def add_assignees(
    client: GitHubClient,
    token: str,
    repo: str,
    number: int,
    logins: list[str],
) -> list[str]:
    what = "POST /repos/{repo}/issues/{number}/assignees"
    response = client.request(
        "POST",
        f"/repos/{repo}/issues/{int(number)}/assignees",
        what=what,
        bearer=token,
        json={"assignees": list(logins)},
        ok=(201,),
    )
    try:
        answer = response.json()
    except ValueError as exc:
        raise GitHubError(response.status_code, f"{what} (invalid JSON)") from exc
    return [
        str(assignee["login"])
        for assignee in answer.get("assignees", [])
        if isinstance(assignee, dict) and isinstance(assignee.get("login"), str)
    ]


@local
def edit_body(
    client: GitHubClient, token: str, repo: str, number: int, body: str
) -> None:
    client.request(
        "PATCH",
        f"/repos/{repo}/issues/{int(number)}",
        what="PATCH /repos/{repo}/issues/{number}",
        bearer=token,
        json={"body": body},
        ok=(200,),
    )


@local
def blocked_by(
    client: GitHubClient, token: str, repo: str, number: int
) -> list[dict[str, Any]]:
    """The issue's native blockers, every page; raises on any failure, so a
    caller never mistakes an unreadable list for a missing link."""
    return client.paginate_list(
        f"/repos/{repo}/issues/{int(number)}/dependencies/blocked_by",
        bearer=token,
        what="GET /repos/{repo}/issues/{n}/dependencies/blocked_by",
    )


def add_blocked_by(
    client: GitHubClient, token: str, repo: str, number: int, blocker_id: int
) -> None:
    """Native `blocked by` the issue whose database id is `blocker_id` (any
    repository GitHub lets the token see)."""
    client.request(
        "POST",
        f"/repos/{repo}/issues/{int(number)}/dependencies/blocked_by",
        what="POST /repos/{repo}/issues/{n}/dependencies/blocked_by",
        bearer=token,
        json={"issue_id": int(blocker_id)},
        ok=(200, 201),
    )


_BODY_EDITS = """
query IssueBodyEdits($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      userContentEdits(first: 20) { totalCount nodes { editedAt diff } }
    }
  }
}
"""


def body_edits(
    client: GitHubClient, token: str, repo: str, number: int
) -> tuple[list[dict[str, Any]], bool]:
    """The issue body's newest versions (GitHub lists them newest first, so
    `first`), returned oldest first: GitHub keeps each edit's whole text in
    `diff`, the original among them once edited (null when lost), and
    whether they are the whole history with every text.
    Raises when unreadable: a caller never mistakes it for no edit."""
    owner, name = repo.split("/", 1)
    what = "query IssueBodyEdits"
    data = client.graphql(
        _BODY_EDITS,
        {"owner": owner, "name": name, "number": int(number)},
        bearer=token,
        what=what,
    )
    issue = (data.get("repository") or {}).get("issue")
    edits = issue.get("userContentEdits") if isinstance(issue, dict) else None
    nodes = edits.get("nodes") if isinstance(edits, dict) else None
    if not isinstance(nodes, list):
        raise GitHubError(200, f"{what} (without userContentEdits)")
    total = edits.get("totalCount")
    whole = (
        isinstance(total, int)
        and not isinstance(total, bool)
        and total <= len(nodes)
        and all(isinstance(n, dict) and isinstance(n.get("diff"), str) for n in nodes)
    )
    nodes = [n for n in nodes if isinstance(n, dict)]
    # The connection's order, not `editedAt`: edits saved within one
    # timestamp would sort in an arbitrary order (constitution III).
    return nodes[::-1], whole
