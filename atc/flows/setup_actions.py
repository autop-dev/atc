"""The setup plan's fenced GitHub writes (control spec 044 US6)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any, NoReturn

from psycopg.types.json import Jsonb

from atc.flows import setup_facts
from atc.github import contents, issues, pulls, queries, refs, trees
from atc.github.client import GitHubError
from atc.store import actions as outbox
from atc.store import intake
from atc.store.authoring import AuthoringStore

SETUP_SCAFFOLD_REF = setup_facts.SETUP_SCAFFOLD_REF
SETUP_SCAFFOLD_VERSION = setup_facts.SETUP_SCAFFOLD_VERSION
SCAFFOLD_REPO = "autop-dev/skills"
SCAFFOLD_ROOT = "templates/control-repo"
SCAFFOLD_CAP = 262_144
_CLOSING_KEYWORD = re.compile(
    r"\b(?:close(?:s|d)?|fix(?:es|ed)?|resolve(?:s|d)?)\b", re.IGNORECASE
)
_BACKTICKS = re.compile(r"`+")


def _fence(ctx: Any, action: outbox.Action) -> None:
    from atc.actions import _Skip

    if not outbox.claim_current(ctx.svc.database(), action):
        raise _Skip("the action's claim is no longer current")


def _record(ctx: Any, action: outbox.Action, **result: Any) -> None:
    """Record one repository step and complete the session under its claim."""
    from atc.actions import _Skip

    sid, rid = str(action.payload["session_id"]), int(action.payload["repo_id"])
    with ctx.svc.database().transaction() as conn:
        if not outbox.hold_claim(conn, action):
            raise _Skip("the action's claim is no longer current")
        store = AuthoringStore(ctx.svc.database(), action.workspace_id)
        step = "labels" if action.kind == "setup_labels" else "pr"
        session = store.record_filing(
            sid, repos={rid: result}, repo_step=step, conn=conn
        )
        conn.execute(
            "INSERT INTO audit_log (workspace_id, action, detail) VALUES (%s, %s, %s)",
            (
                action.workspace_id,
                "setup.action",
                Jsonb(
                    {
                        "action_id": action.id,
                        "project_id": action.project_id,
                        "session_id": sid,
                        "repo_id": rid,
                        "kind": action.kind,
                        "outcome": result,
                    }
                ),
            ),
        )
        rows = conn.execute(
            "SELECT repo_id, array_agg(kind) AS kinds FROM plane_actions "
            "WHERE workspace_id = %s AND project_id = %s AND group_key = %s "
            "AND kind = ANY(%s) GROUP BY repo_id",
            (
                action.workspace_id,
                action.project_id,
                f"setup:{sid}",
                ["setup_labels", "setup_pr"],
            ),
        ).fetchall()
        filed = dict((session.filing or {}).get("repos") or {})
        complete = bool(rows)
        for row in rows:
            value = filed.get(str(row["repo_id"])) or {}
            kinds = set(row["kinds"] or ())
            complete = complete and not value.get("error")
            complete = complete and (
                "setup_labels" not in kinds or value.get("labels") == "done"
            )
            complete = complete and ("setup_pr" not in kinds or bool(value.get("pr")))
        if complete and session.state == "filing":
            store.transition(conn, sid, ("filing",), "filed")


def _fail(ctx: Any, action: outbox.Action, reason: str) -> NoReturn:
    from atc.actions import _Skip

    _record(ctx, action, error=reason)
    raise _Skip(reason)


def ensure_labels(ctx: Any, action: outbox.Action) -> dict[str, Any]:
    """Ensure the CLI's label set as Autop ATC, once per outbox action."""
    names = []
    try:
        for name, color, description in setup_facts.SETUP_LABELS:
            issues.ensure_label(
                ctx.svc.github,
                ctx.token,
                ctx.repo,
                name,
                color,
                description,
                before_write=lambda: _fence(ctx, action),
            )
            names.append(name)
    except GitHubError as exc:
        _record(ctx, action, error=str(exc))
        raise
    _record(ctx, action, labels="done")
    return {"labels": names}


def _scaffold(ctx: Any) -> list[tuple[str, str, str]]:
    # The pinned scaffold is public and outside the tenant's installation.
    # Do not send tenant credentials to it or mint an installation-wide token.
    manifest_text = ctx.svc.github.get_capped(
        queries._contents_url(SCAFFOLD_REPO, f"{SCAFFOLD_ROOT}/manifest.json"),
        what="GET public scaffold manifest",
        bearer=None,
        cap=SCAFFOLD_CAP,
        params={"ref": SETUP_SCAFFOLD_REF},
        accept="application/vnd.github.raw+json",
    )
    try:
        manifest = json.loads(manifest_text or "")
        files = manifest["files"]
        if manifest.get("version") != SETUP_SCAFFOLD_VERSION or not isinstance(
            files, Mapping
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        raise GitHubError(400, "scaffold_hash") from None

    source = trees.read_tree(ctx.svc.github, None, SCAFFOLD_REPO, SETUP_SCAFFOLD_REF)
    entries = {entry["path"]: entry for entry in source["tree"]}
    copied = []
    for path, entry in files.items():
        if not isinstance(entry, Mapping) or entry.get("mode") != "copy":
            continue
        digest = entry.get("sha256")
        if not isinstance(path, str) or not isinstance(digest, str):
            raise GitHubError(400, "scaffold_hash")
        source_entry = entries.get(f"{SCAFFOLD_ROOT}/{path}", {})
        mode = source_entry.get("mode")
        if source_entry.get("type") != "blob" or mode not in {"100644", "100755"}:
            raise GitHubError(400, "scaffold_mode")
        data = ctx.svc.github.get_capped(
            queries._contents_url(SCAFFOLD_REPO, f"{SCAFFOLD_ROOT}/{path}"),
            what="GET public scaffold file",
            bearer=None,
            cap=SCAFFOLD_CAP,
            params={"ref": SETUP_SCAFFOLD_REF},
            accept="application/vnd.github.raw+json",
        )
        if data is None or hashlib.sha256(data).hexdigest() != digest:
            raise GitHubError(400, "scaffold_hash")
        try:
            copied.append((path, data.decode(), mode))
        except UnicodeDecodeError:
            raise GitHubError(400, "scaffold_hash") from None
    return copied


def _inline_code(value: object) -> str:
    text = str(value).replace("|", "\\|")
    fence = "`" * (max((len(run) for run in _BACKTICKS.findall(text)), default=0) + 1)
    padding = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{padding}{text}{padding}{fence}"


def _pr_body(action: outbox.Action) -> str:
    description = _CLOSING_KEYWORD.sub(
        "Addresses", str(action.payload["pr"]["body"]).rstrip()
    )
    sections = [description]
    if action.payload.get("bootstrap"):
        sections.append(f"Scaffold version: {SETUP_SCAFFOLD_VERSION}")
    rows = []
    for planned in action.payload.get("files") or ():
        for check in planned.get("verification") or ():
            command = _inline_code(check.get("command") or "")
            status = check.get("exit_status")
            rows.append(f"| {command} | {'—' if status is None else status} |")
    table = ["## Verification", "", "| Command | Exit status |", "| --- | ---: |"]
    table.extend(rows or ["| No commands | — |"])
    sections.append("\n".join(table))
    sections.append(
        f"Autop-setup: {action.payload['session_id']}/{action.payload['repo_id']}"
    )
    return "\n\n".join(sections)


def write_pr(ctx: Any, action: outbox.Action) -> dict[str, Any]:
    """Write one setup branch and open or reuse its PR as Autop Coder."""
    rid = int(action.payload["repo_id"])
    with ctx.svc.database().transaction() as conn:
        live = intake.live_installation(conn, "coder", ctx.account_id)
        covering = intake.covering_installation(conn, "coder", rid)
    if live is None or live.status != "active":
        _fail(
            ctx,
            action,
            f"Autop Coder is not installed on the organisation for {ctx.repo}",
        )
    if covering is None:
        _fail(ctx, action, f"Autop Coder is not installed on {ctx.repo}")

    try:
        token = (
            ctx.svc.apps["coder"]
            .installation_token(
                covering,
                repository_ids=[rid],
                permissions={"contents": "write", "pull_requests": "write"},
                fresh=True,
            )
            .token
        )
        _private, default = contents.live_repo(ctx.svc.github, token, ctx.repo)
        base_sha = refs.branch_sha(ctx.svc.github, token, ctx.repo, default)
        if base_sha is None:
            raise GitHubError(404, "GET default branch ref")
        branch = f"autop/setup-{action.payload['session_id']}"
        if refs.branch_sha(ctx.svc.github, token, ctx.repo, branch) is None:
            _fence(ctx, action)
            refs.create_ref(
                ctx.svc.github, token, ctx.repo, f"refs/heads/{branch}", base_sha
            )

        if action.payload.get("bootstrap"):
            trees.put_files(
                ctx.svc.github,
                token,
                ctx.repo,
                branch,
                _scaffold(ctx),
                before_write=lambda: _fence(ctx, action),
            )
        for planned in action.payload.get("files") or ():
            path, text = str(planned["path"]), str(planned["content"])
            contents.put_file(
                ctx.svc.github,
                token,
                ctx.repo,
                path,
                text,
                f"chore(autop): {path}",
                branch,
                before_write=lambda: _fence(ctx, action),
            )

        pull = pulls.open_by_head(ctx.svc.github, token, ctx.repo, branch)
        if pull is None:
            _fence(ctx, action)
            pull = pulls.create_pull(
                ctx.svc.github,
                token,
                ctx.repo,
                title=str(action.payload["pr"]["title"]),
                body=_pr_body(action),
                head=branch,
                base=default,
            )
        number, url = pull.get("number"), pull.get("html_url")
        if (
            isinstance(number, bool)
            or not isinstance(number, int)
            or not isinstance(url, str)
            or not url
        ):
            raise GitHubError(502, "setup pull request (malformed response)")
    except GitHubError as exc:
        _record(ctx, action, error=str(exc))
        raise

    reference = f"{ctx.repo}#{number}"
    _record(ctx, action, pr={"ref": reference, "url": url})
    return {"pr": reference, "url": url}
