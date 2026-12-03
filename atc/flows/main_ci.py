"""Outage-first default-branch CI triage and same-run recovery (C24).

The plane closes a transient incident only when the original failed run
passes on rerun, proving recovery without a code change. A green run from a
different commit is not evidence that an outage report was unnecessary.
"""

from __future__ import annotations

import re
from typing import Any

from atc.github import issues


def report_body(repo: str, branch: str, workflow: str, run_url: str) -> str:
    return (
        f"`{workflow}` failed on the default branch (`{branch}`) of `{repo}`.\n\n"
        f"Failing run: {run_url}\n\n"
        "Filed automatically by Autop: this failure is **not** on a pull request, "
        "so the CI-auto-fix path cannot act on it — that works by pushing to a PR "
        "branch, and the default branch is protected.\n\n"
        "### What to do\n"
        "1. **Check for CI outages first.** Check https://www.githubstatus.com/ "
        "and its incident history for an Actions/hosted-runner incident overlapping "
        "the failing run. Record the incident link and timing before a verdict. "
        "An unavailable status page is unknown, not proof of no outage.\n"
        f"2. Read the run log ({run_url}) and job annotations. Give an "
        "evidence-backed verdict: provider outage, transient/infra flake, real "
        "regression, or unknown. An unrelated outage does not excuse a failing "
        "test; jobs that never acquired a runner do not prove a regression.\n"
        "3. For an outage, wait for recovery, then rerun the original failed "
        "run at the same commit. If it passes without a code change, close this "
        "issue as **not planned / not needed**, with the recovery evidence. "
        "Do not create a repair PR for an outage. A passing rerun also resolves "
        "a transient flake; ATC closes this report automatically on that event.\n"
        "4. If the same-commit rerun still fails, investigate its evidence. "
        "For a real regression, fix it on a branch and open a PR as usual. "
        "Keep unknown or unresolved failures open.\n"
    )


def matches(item: dict[str, Any], *, repo: str, bot: str, recovery: dict) -> bool:
    """Only an ATC-authored report of this exact run can be auto-closed.

    Match the original body prefix as well as title/author, including reports
    filed before C24. Human edits outside this identifying prefix are kept.
    """
    prefix = (
        f"`{recovery['workflow']}` failed on the default branch "
        f"(`{recovery['branch']}`) of `{repo}`.\n\n"
        f"Failing run: {recovery['run_url']}\n\n"
        "Filed automatically by Autop:"
    )
    return (
        item.get("state") == "open"
        and "pull_request" not in item
        and item.get("title")
        == f"{recovery['branch']} is red: {recovery['workflow']} failed"
        and (item.get("user") or {}).get("login") == bot
        and "autop" in issues.label_names(item)
        and str(item.get("body") or "").startswith(prefix)
    )


def plan_recovery(w, d, run: dict) -> None:
    from atc.flows.intake import planned

    branch = str(run.get("head_branch") or "")
    default = str((d.payload.get("repository") or {}).get("default_branch") or "")
    run_id = run.get("id")
    sha = str(run.get("head_sha") or "")
    if (
        not branch
        or branch != default
        or run.get("event") != "push"
        or run.get("conclusion") != "success"
        or not isinstance(run_id, int)
        or run_id <= 0
        or not re.fullmatch(r"[0-9a-f]{40}", sha)
        or not isinstance(run.get("run_attempt"), int)
        or run["run_attempt"] < 2
    ):
        return
    recovery = {
        "run_id": run_id,
        "sha": sha,
        "branch": branch,
        "workflow": str(run.get("name") or ""),
        # Construct the URL ourselves; never trust a webhook URL for identity.
        "run_url": f"{w.svc.github.web_url}/{w.repo}/actions/runs/{run_id}",
    }
    for item in w.svc.github.paginate_list(
        f"/repos/{w.repo}/issues?state=open&labels=autop",
        bearer=w.token,
        what="GET /repos/{repo}/issues?labels=autop",
    ):
        if matches(item, repo=w.repo, bot=w.bots["atc"], recovery=recovery):
            number = int(item["number"])
            w.act(
                f"intake:{d.delivery}:main-recovery:{number}",
                [
                    planned(
                        "close_issue",
                        f"main-recovered:{w.repo_id}:{number}:{d.delivery}",
                        w.repo_id,
                        number,
                        main_ci_recovery=recovery,
                        reason="not_planned",
                        comment=(
                            "CI recovery verdict: the original failed run passed "
                            f"on rerun at the same commit `{sha}`: "
                            f"{recovery['run_url']}. No code change was needed. "
                            "Closing this transient CI report as not planned / "
                            "not needed."
                        ),
                    )
                ],
            )


def recovered(ctx, current: dict, recovery: dict) -> bool:
    """Revalidate at the mutation boundary; stale green deliveries fail closed."""
    if not matches(current, repo=ctx.repo, bot=ctx.bot, recovery=recovery):
        return False
    run = ctx.svc.github.request(
        "GET",
        f"/repos/{ctx.repo}/actions/runs/{int(recovery['run_id'])}",
        what="GET /repos/{repo}/actions/runs/{id}",
        bearer=ctx.token,
    ).json()
    original_passed = (
        run.get("status") == "completed"
        and run.get("conclusion") == "success"
        and run.get("head_sha") == recovery["sha"]
        and run.get("head_branch") == recovery["branch"]
        and run.get("name") == recovery["workflow"]
        and run.get("event") == "push"
        and isinstance(run.get("run_attempt"), int)
        and run["run_attempt"] >= 2
    )
    workflow_id = run.get("workflow_id")
    if not original_passed or not isinstance(workflow_id, int) or workflow_id <= 0:
        return False
    # Filing deduplicates by open title, so a later red run may share this
    # report. Recovery of the older run must not hide that newer failure.
    latest = (
        ctx.svc.github.request(
            "GET",
            f"/repos/{ctx.repo}/actions/workflows/{workflow_id}/runs",
            what="GET /repos/{repo}/actions/workflows/{id}/runs",
            bearer=ctx.token,
            params={"branch": recovery["branch"], "event": "push", "per_page": 1},
        )
        .json()
        .get("workflow_runs")
        or []
    )
    return bool(
        latest
        and latest[0].get("status") == "completed"
        and latest[0].get("conclusion") == "success"
    )
