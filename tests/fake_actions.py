"""The fake GitHub's Actions endpoints for CI reruns (a mixin of
`FakeGitHub`, control spec 020): a head's workflow runs, paged and refused
with 403 without the installation's `actions: read` (or write), and "re-run
failed jobs" / "re-run workflow", refused with 403 without `actions: write`
and with 503 while `reruns_down` (or once `fail_rerun_after` reruns applied);
a run that is
not completed is refused with 403, as GitHub refuses to re-run a running
workflow."""

from __future__ import annotations

import httpx


class ActionsEndpoints:
    def _actions_runs(self, method: str, path: str, url, bearer):
        """A head's workflow runs and "re-run failed jobs" (spec 020)."""
        parts = path.split("/")
        if parts[1:2] != ["repos"] or parts[4:6] != ["actions", "runs"]:
            return None
        repo = f"{parts[2]}/{parts[3]}"
        head = url.params.get("head_sha")
        if len(parts) == 6 and method == "GET" and head:
            inst = self._authorised(bearer, repo)
            if inst is None:
                return httpx.Response(404)
            if inst.permissions.get("actions") not in {"read", "write"}:
                return httpx.Response(403, json={"message": "Resource not accessible"})
            runs = [
                run
                for (r, _), run in sorted(self.workflow_runs.items())
                if r == repo and run.get("head_sha") == head
            ]
            page = int(url.params.get("page", "1"))
            per = int(url.params.get("per_page", "30"))
            return httpx.Response(
                200,
                json={
                    "total_count": len(runs),
                    "workflow_runs": runs[(page - 1) * per : page * per],
                },
            )
        rerun_kind = parts[7] if len(parts) == 8 else ""
        if rerun_kind not in {"rerun-failed-jobs", "rerun"} or method != "POST":
            return None
        inst = self._authorised(bearer, repo)
        if inst is None:
            return httpx.Response(404)
        if inst.permissions.get("actions") != "write":
            return httpx.Response(403, json={"message": "Resource not accessible"})
        if self.reruns_down or self.fail_rerun_after == 0:
            self.fail_rerun_after = None
            return httpx.Response(503, json={"message": "unavailable"})
        if self.fail_rerun_after:
            self.fail_rerun_after -= 1
        run = self.workflow_runs.get((repo, int(parts[6])))
        if run is None:
            return httpx.Response(404)
        if run.get("status") != "completed":
            return httpx.Response(
                403, json={"message": "This workflow is already running"}
            )
        # A rerun is the run's next attempt, as on GitHub.
        run.update(status="queued", conclusion=None, run_attempt=run["run_attempt"] + 1)
        self.writes.append(
            {
                "app": inst.app,
                "repo": repo,
                "number": run["id"],
                "what": (
                    "rerun_failed_jobs"
                    if rerun_kind == "rerun-failed-jobs"
                    else "rerun_workflow"
                ),
                "body": {},
            }
        )
        return httpx.Response(201, json={})
