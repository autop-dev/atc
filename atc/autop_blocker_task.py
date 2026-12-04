"""File and link the bug that explains work parked by an Autop guard."""

from __future__ import annotations

import re
from typing import Any

from atc.github import issues
from atc.github.client import GitHubUnavailable
from atc.redact import redact_text
from atc.store import actions as store

ACTION = "file_autop_blocker"
LABELS = {
    "bug": ("d73a4a", "Something is not working"),
    "autop-blocker": ("b60205", "Autop defect blocking automated work"),
}
_FP = re.compile(r"[0-9a-f]{12}")
_ZWSP = "\u200b"


def marker(fingerprint: str) -> str:
    return f"<!-- autop:autop-blocker:{fingerprint} -->"


def _safe(value: Any, size: int) -> str:
    text = " ".join(redact_text(str(value or ""), max_len=size).split())
    text = text.replace("<!--", f"<!{_ZWSP}--").replace("@", f"@{_ZWSP}")
    return text.encode()[:size].decode("utf-8", "ignore")


def _comment(ctx: Any, action: store.Action, repo: str, number: int, body: str):
    token = f"<!-- autop:autop-blocker-action:{action.id} -->"
    gh, auth = ctx.svc.github, ctx.token_for_repo(repo)
    if not issues.find_comment(gh, auth, repo, number, token, ctx.bot):
        _fence(ctx, action)
        issues.comment(gh, auth, repo, number, f"{body}\n\n{token}")


def _fence(ctx: Any, action: store.Action) -> None:
    if not store.claim_current(ctx.svc.database(), action):
        raise GitHubUnavailable(0, "the action claim lapsed before a write")


def file(ctx: Any, action: store.Action) -> dict[str, Any]:
    """Create or reuse the blocker, then link and explain the parked target."""
    from atc.actions import _Skip
    from atc.flows import autop_blocker

    payload = action.payload
    target = payload.get("target") if isinstance(payload.get("target"), dict) else {}
    fingerprint = str(payload.get("fingerprint") or "")
    blockers = payload.get("blockers")
    if not (
        _FP.fullmatch(fingerprint)
        and isinstance(blockers, list)
        and blockers
        and str(target.get("repo") or "").partition("/")[0].casefold()
        == ctx.org.casefold()
        and type(target.get("number")) is int
        and target["number"] > 0
        and action.job_id
    ):
        raise _Skip("invalid Autop-blocker filing scope")
    gh, auth = ctx.svc.github, ctx.token
    key = f"autop-blocker:{ctx.repo.casefold()}:{fingerprint}"
    with ctx.svc.database().transaction() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
        listed = gh.paginate_list(
            f"/repos/{ctx.repo}/issues?state=open",
            bearer=auth,
            what="GET /repos/{repo}/issues?state=open",
        )
        found = next(
            (
                item
                for item in listed
                if "pull_request" not in item
                and marker(fingerprint) in str(item.get("body") or "")
            ),
            None,
        )
        note = "reused"
        job_url = f"{ctx.svc.settings.web_origin.rstrip('/')}/jobs/{action.job_id}"
        if found and job_url in str(found.get("body") or ""):
            note = "filed"
        if found is None:
            for name, values in LABELS.items():
                issues.ensure_label(
                    gh, auth, ctx.repo, name, *values, lambda: _fence(ctx, action)
                )
            title = f"Autop blocker: {_safe(blockers[0].get('guard'), 40)} refused "
            title += _safe(blockers[0].get("operation"), 60)
            share = max(120, 2_800 // len(blockers))
            evidence = "\n".join(
                f"- Message: {_safe(item.get('message'), share * 2 // 3)}\n"
                f"  Gate: `{_safe(item.get('gate'), share // 3)}`"
                for item in blockers
            )
            target_url = (
                f"{ctx.svc.settings.github_web_url}/{target['repo']}"
                f"/issues/{target['number']}"
            )
            body = (
                f"{marker(fingerprint)}\nAutop parked automated work because one of "
                "its own guards refused an operation.\n\n"
                f"- Guard: `{_safe(blockers[0].get('guard'), 40)}`\n"
                f"- Operation: `{_safe(blockers[0].get('operation'), 60)}`\n"
                f"- Job: {job_url}\n- Blocked target: {target_url}\n\n"
                f"## Evidence\n\n{evidence}\n"
            )
            _fence(ctx, action)
            found = issues.create_issue(
                gh,
                auth,
                ctx.repo,
                title=title,
                body=body.encode()[:4_096].decode("utf-8", "ignore"),
                labels=list(LABELS),
            )
            note = "filed"
    blocker_number, blocker_id = int(found["number"]), int(found["id"])
    with ctx.svc.database().transaction() as conn:
        autop_blocker.bind(
            conn,
            action.workspace_id,
            action.project_id,
            ctx.repo,
            fingerprint,
            str(action.job_id),
            blocker_number,
        )
    repo, number = str(target["repo"]), int(target["number"])
    auth = ctx.token_for_repo(repo)
    if "pull_request" not in issues.issue(gh, auth, repo, number):
        linked = issues.blocked_by(gh, auth, repo, number)
        if not any(item.get("id") == blocker_id for item in linked):
            _fence(ctx, action)
            issues.add_blocked_by(gh, auth, repo, number, blocker_id)
    blocker_url = (
        f"{ctx.svc.settings.github_web_url}/{ctx.repo}/issues/{blocker_number}"
    )
    if note == "reused":
        _comment(
            ctx,
            action,
            ctx.repo,
            blocker_number,
            f"Another job parked on this blocker: {job_url}\n\n"
            f"Blocked target: {repo}#{number}",
        )
    _comment(
        ctx,
        action,
        repo,
        number,
        f"<!-- autop -->\nAutop parked this work on blocker "
        f"[{ctx.repo}#{blocker_number}]({blocker_url}).",
    )
    return {"issue": blocker_number, "note": note}
