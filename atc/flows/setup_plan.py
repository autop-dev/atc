"""Validate, settle and decide a setup write plan (control spec 044 US5)."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from atc.db import Conflict, Rejected
from atc.flows import authoring_validate
from atc.redact import redact_text
from atc.services import Services
from atc.store import actions as outbox
from atc.store.authoring import AuthoringStore, Session
from atc.store.records import Project

CLAUDE_IMPORT = "@AGENTS.md\n"
SETUP_PATHS = {
    "product": frozenset(("AGENTS.md", "CLAUDE.md")),
    "control": frozenset(
        (
            "AGENTS.md",
            "CLAUDE.md",
            "specs/README.md",
            "profile/README.md",
            ".specify/memory/constitution.md",
        )
    ),
}
MAX_TOTAL_BYTES = 512 * 1024
MAX_FILE_BYTES = 64 * 1024
MAX_PR_BODY_BYTES = 16 * 1024
MAX_PR_TITLE_CHARS = 120
MAX_FILES_PER_REPO = 6
MAX_COMMANDS = 8
MAX_COMMAND_NAME_CHARS = 40
MAX_COMMAND_CHARS = 200
_KINDS = ("labels", "file", "control_bootstrap")
_BOOTSTRAP_FILES = {"AGENTS.md", ".specify/memory/constitution.md"}


def _store(workspace_id: str) -> AuthoringStore:
    return AuthoringStore(None, workspace_id)  # type: ignore[arg-type]


def _size(value: Any) -> int | None:
    try:
        return len(value.encode()) if isinstance(value, str) else None
    except UnicodeEncodeError:
        return None


def _present(
    facts: Mapping[str, Any], repo: str, path: str, control: str
) -> bool | None:
    if repo.lower() == control.lower():
        target = facts.get("control_repo") or facts.get("control")
    else:
        target = next(
            (
                item
                for item in facts.get("repos") or facts.get("repositories") or ()
                if isinstance(item, Mapping)
                and str(
                    item.get("full_name") or item.get("repo") or item.get("name")
                ).lower()
                == repo.lower()
            ),
            None,
        )
    if not isinstance(target, Mapping) or target.get("error"):
        return None
    if repo.lower() == control.lower() and path == "profile/README.md":
        profiles = target.get("profiles")
        return "README" in profiles if isinstance(profiles, list) else None
    files = target.get("files")
    value = files.get(path) if isinstance(files, Mapping) else None
    return value if isinstance(value, bool) else None


def validate(
    plan: Any,
    *,
    project_repos: Iterable[Any],
    control: str,
    facts: Mapping[str, Any],
) -> list[str]:
    """Re-apply every write-plan rule, naming the failing write and rule."""
    if not isinstance(plan, Mapping):
        return ["invalid_json"]
    if plan.get("kind", "plan") != "plan":
        return ["unknown_kind"]
    if authoring_validate.redacts(
        {key: value for key, value in plan.items() if key != "writes"}
    ):
        return ["redaction_would_alter"]
    if "reply" in plan and (
        not isinstance(plan["reply"], str) or not plan["reply"].strip()
    ):
        return ["empty_reply"]
    choices = plan.get("choices")
    if choices is not None and (
        not isinstance(choices, list)
        or len(choices) > 6
        or any(not isinstance(choice, str) or len(choice) > 120 for choice in choices)
    ):
        return ["choices_too_many"]
    writes = plan.get("writes")
    if not isinstance(writes, list) or not writes:
        return ["empty_plan"]
    try:
        if (
            len(json.dumps(plan, ensure_ascii=False, allow_nan=False).encode())
            > MAX_TOTAL_BYTES
        ):
            return ["too_large"]
    except (TypeError, ValueError, UnicodeEncodeError):
        return ["invalid_json"]
    errors: list[str] = []

    def add(index: int, rule: str) -> None:
        value = f"writes[{index}]: {rule}"
        if value not in errors:
            errors.append(value)

    allowed = {
        str(item.get("full_name") if isinstance(item, Mapping) else item).lower()
        for item in project_repos
    } | {control.lower()}
    valid: list[tuple[int, Mapping[str, Any], str]] = []
    for index, write in enumerate(writes):
        if not isinstance(write, Mapping):
            add(index, "invalid_json")
            continue
        if write.get("index") != index or isinstance(write.get("index"), bool):
            add(index, "invalid_json")
        kind, repo = write.get("kind"), write.get("repo")
        if kind not in _KINDS:
            add(index, "unknown_kind")
            continue
        if not isinstance(repo, str) or repo.lower() not in allowed:
            add(index, "repo_outside_project")
            continue
        valid.append((index, write, repo))
        if authoring_validate.redacts(write):
            add(index, "redaction_would_alter")
        if kind == "file":
            path, content = write.get("path"), write.get("content")
            role = "control" if repo.lower() == control.lower() else "product"
            if not isinstance(path, str) or path not in SETUP_PATHS[role]:
                add(index, "path_not_allowed")
            size = _size(content)
            if size is None:
                add(index, "invalid_json")
            elif size > MAX_FILE_BYTES:
                add(index, "content_too_large")
            if path == "CLAUDE.md" and content != CLAUDE_IMPORT:
                add(index, "claude_md_not_import")
            present, replaces = (
                _present(facts, repo, str(path), control),
                write.get("replaces"),
            )
            if present is None or not isinstance(replaces, bool) or replaces != present:
                add(index, "replaces_mismatch")
            commands = write.get("commands")
            if role == "product" and path == "AGENTS.md" and not commands:
                add(index, "commands_missing")
            elif commands is not None:
                if not isinstance(commands, list):
                    add(index, "command_invalid")
                elif len(commands) > MAX_COMMANDS:
                    add(index, "commands_too_many")
                elif any(
                    not isinstance(command, Mapping)
                    or not isinstance(command.get("name"), str)
                    or not command["name"].strip()
                    or len(command["name"]) > MAX_COMMAND_NAME_CHARS
                    or not isinstance(command.get("command"), str)
                    or not command["command"].strip()
                    or len(command["command"]) > MAX_COMMAND_CHARS
                    or "\n" in command["command"]
                    or "\r" in command["command"]
                    for command in commands
                ):
                    add(index, "command_invalid")
            verification = write.get("verification")
            if verification is not None and (
                not isinstance(verification, list)
                or any(
                    not isinstance(item, Mapping)
                    or not isinstance(item.get("name"), str)
                    or not isinstance(item.get("command"), str)
                    or (
                        item.get("exit_status") is not None
                        and (
                            not isinstance(item.get("exit_status"), int)
                            or isinstance(item.get("exit_status"), bool)
                        )
                    )
                    or not isinstance(item.get("seconds"), (int, float))
                    or isinstance(item.get("seconds"), bool)
                    or item["seconds"] < 0
                    or not isinstance(item.get("note"), str)
                    for item in verification
                )
            ):
                add(index, "invalid_json")
        elif kind == "control_bootstrap":
            if repo.lower() != control.lower():
                add(index, "bootstrap_not_control")
            script = ".specify/scripts/bash/create-new-feature.sh"
            if _present(facts, control, script, control) is not False:
                add(index, "bootstrap_not_needed")
            files = write.get("files")
            if (
                not isinstance(files, Mapping)
                or set(files) != _BOOTSTRAP_FILES
                or any(
                    not isinstance(text, str) or "{{" in text for text in files.values()
                )
            ):
                add(index, "bootstrap_files")
            elif any(_size(text) > MAX_FILE_BYTES for text in files.values()):
                add(index, "content_too_large")

    by_repo: dict[str, list[tuple[int, Mapping[str, Any]]]] = {}
    bootstraps = []
    for index, write, repo in valid:
        by_repo.setdefault(repo.lower(), []).append((index, write))
        if write["kind"] == "control_bootstrap":
            bootstraps.append(index)
    for index in bootstraps[1:]:
        add(index, "bootstrap_duplicate")
    for selected in by_repo.values():
        labels = [index for index, write in selected if write["kind"] == "labels"]
        files = [(index, write) for index, write in selected if write["kind"] == "file"]
        for index in labels[1:]:
            add(index, "labels_duplicate")
        for index, _write in files[MAX_FILES_PER_REPO:]:
            add(index, "too_many_files")
        writable = [
            (index, write) for index, write in selected if write["kind"] != "labels"
        ]
        if not writable:
            continue
        if writable[0][1].get("pr") is None:
            add(writable[0][0], "pr_missing")
        prs = [
            (index, write["pr"])
            for index, write in writable
            if write.get("pr") is not None
        ]
        for index, _pr in prs[1:]:
            add(index, "pr_duplicate")
        for index, pr in prs:
            if not isinstance(pr, Mapping):
                add(index, "pr_missing")
                continue
            title, body = pr.get("title"), pr.get("body")
            if (
                not isinstance(title, str)
                or not title.strip()
                or len(title) > MAX_PR_TITLE_CHARS
                or "\n" in title
                or "\r" in title
            ):
                add(index, "pr_title")
            if _size(body) is None or _size(body) > MAX_PR_BODY_BYTES:
                add(index, "pr_body_too_large")
    return errors


def settle_plan(conn, plan_ctx, session: Session, result, facts) -> None:
    packet = plan_ctx.packet
    control = str((packet.get("control") or {}).get("full_name") or plan_ctx.repo)
    errors = validate(
        result,
        project_repos=packet.get("repositories") or (),
        control=control,
        facts=facts,
    )
    store = _store(plan_ctx.workspace_id)
    if errors:
        message = redact_text(
            "The plan was not valid: " + "; ".join(errors[:80]), max_len=4000
        )
        store.add_message(session.id, "plane", message, job_id=plan_ctx.id, conn=conn)
        store.transition(conn, session.id, ("turn_queued", "turn_running"), "open")
        return
    proposal = {
        "kind": "write_plan",
        "plan": 1,
        "writes": list(result["writes"]),
        "scaffold": {
            "ref": packet["scaffold"]["ref"],
            "version": packet["scaffold"]["version"],
        },
        "discarded": False,
        "validation": [],
    }
    store.record_result(session.id, proposal=proposal, validation=[], conn=conn)
    store.transition(conn, session.id, ("turn_queued", "turn_running"), "proposed")


def _repos(conn: Any, project: Project) -> dict[str, dict[str, Any]]:
    ids = [*map(int, project.repo_ids), int(project.control_repo_id)]
    rows = conn.execute(
        "SELECT id, full_name FROM github_repos WHERE id = ANY(%s) AND account_id = %s",
        (ids, int(project.account_id)),
    ).fetchall()
    return {str(row["full_name"]).lower(): dict(row) for row in rows}


def _actions(
    session: Session,
    repos: Mapping[str, Mapping[str, Any]],
    control_repo_id: int,
) -> list[outbox.Planned]:
    grouped: dict[int, list[dict]] = {}
    for write in (session.proposal or {}).get("writes") or ():
        row = repos.get(str(write.get("repo") or "").lower())
        if row is None:
            raise Rejected("the plan names a repository outside the project")
        grouped.setdefault(int(row["id"]), []).append(dict(write))
    results = dict((session.filing or {}).get("repos") or {})
    sid, planned = session.id, []
    for rid, writes in grouped.items():
        result = results.get(str(rid)) or {}
        if (
            any(write["kind"] == "labels" for write in writes)
            and result.get("labels") != "done"
        ):
            payload = {"repo_id": rid, "session_id": sid}
            planned.append(
                outbox.Planned(
                    "setup_labels", f"setup:{sid}:{rid}:labels", rid, payload=payload
                )
            )
    for rid, writes in grouped.items():
        writable = [write for write in writes if write["kind"] != "labels"]
        result = results.get(str(rid)) or {}
        if not writable or result.get("pr"):
            continue
        files, bootstrap = [], None
        scaffold = dict((session.proposal or {}).get("scaffold") or {})
        for write in writable:
            if write["kind"] == "file":
                files.append(
                    {key: write[key] for key in ("path", "content", "replaces")}
                    | {"verification": list(write.get("verification") or ())}
                )
            else:
                files += [
                    {"path": path, "content": text}
                    for path, text in write["files"].items()
                ]
                bootstrap = {
                    "scaffold_ref": scaffold.get("ref"),
                    "version": scaffold.get("version"),
                }
        payload = {
            "repo_id": rid,
            "session_id": sid,
            "files": files,
            "bootstrap": bootstrap,
            "pr": dict(next(write["pr"] for write in writable if write.get("pr"))),
        }
        if rid == control_repo_id:
            payload["scaffold"] = scaffold
        planned.append(
            outbox.Planned("setup_pr", f"setup:{sid}:{rid}:pr", rid, payload=payload)
        )
    return planned


def confirm(
    svc: Services, ws: AuthoringStore, session: Session, project: Project, account: str
) -> Session:
    if session.state not in ("proposed", "filing") or not session.proposal:
        raise Conflict(f"session is {session.state}, not confirmable")
    if session.kind != "setup" or session.project_id != project.id:
        raise Conflict("session belongs to another project")
    with svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT confirmed_by FROM authoring_sessions WHERE workspace_id = %s "
            "AND id = %s FOR UPDATE",
            (ws.workspace_id, session.id),
        ).fetchone()
        who = {} if row and row["confirmed_by"] else {"confirmed_by": account}
        current = ws.transition(
            conn, session.id, ("proposed", "filing"), "filing", **who
        )
        if current.proposal != session.proposal:
            raise Conflict("the plan changed; read the session again")
        outbox.plan(
            conn,
            ws.workspace_id,
            project.id,
            f"setup:{session.id}",
            _actions(current, _repos(conn, project), int(project.control_repo_id)),
            rearm=("failed", "skipped"),
        )
    return current


def discard(
    svc: Services, ws: AuthoringStore, session: Session, account: str
) -> Session:
    del account
    if session.state != "proposed" or not session.proposal or session.kind != "setup":
        raise Conflict(f"session is {session.state}, not discardable")
    with svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT proposal FROM authoring_sessions WHERE workspace_id = %s "
            "AND id = %s FOR UPDATE",
            (ws.workspace_id, session.id),
        ).fetchone()
        if row is None or row["proposal"] != session.proposal:
            raise Conflict("the plan changed; read the session again")
        ws.transition(
            conn,
            session.id,
            ("proposed",),
            "open",
            proposal={**session.proposal, "discarded": True},
        )
        ws.add_message(session.id, "plane", "plan discarded", conn=conn)
    return ws.get(session.id)
