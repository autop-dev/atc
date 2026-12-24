"""An in-process fake of the GitHub endpoints the plane uses (httpx transport).

It enforces what the real GitHub enforces where the plane's correctness
depends on it:

* App JWTs are verified against the App's *public* key and `iss` must be the
  App that owns the installation — so a token minted with the wrong App's key
  fails here as it would on github.com.
* Installation tokens are bound to their installation: an org membership or
  board read with a token from another org's installation is a 404, and a
  token's repository scope is recorded for per-job assertions.
* OAuth codes are single-use; user tokens can be revoked.

`down = True` turns every call into a 503 (GitHub outage).

The same transport serves the package index the plane polls for the latest
runner (`INDEX`, spec 028 US3): `runner_version` is its `info.version`
(`None` answers 503), `index_body` replaces the whole body, and
`index_requests` counts the reads. They are not in `requests`.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import itertools
import json
import re
import urllib.parse
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from tests.fake_actions import ActionsEndpoints
from tests.fake_boardadmin import BoardAdminEndpoints
from tests.fake_contents import ContentsEndpoints
from tests.fake_git_trees import GitTreeEndpoints
from tests.fake_links import LinkEndpoints
from tests.fake_plane import PlaneEndpoints
from tests.fake_refs import RefEndpoints

API = "https://api.github.test"
WEB = "https://github.test"
INDEX = "https://index.example.test/pypi/autop-runner/json"
APP_IDS = {"atc": "101", "coder": "102", "reviewer": "103"}
SCAFFOLD_REF = "77f8c9655b9bb4f2b07cf63d05b175b8eac18ea3"
SCAFFOLD_FILES = {
    ".specify/.gitignore": "*\n!.gitignore\n",
    "specs/README.md": "# Specifications\n",
}
SCAFFOLD_MODES: dict[str, str] = {}

_SHA_RE = re.compile(r"[0-9a-f]{40}")


def _keypair() -> tuple[str, Any, Any]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return pem, key.public_key(), key


# Key generation is slow; one set per test session is plenty.
_KEYS = {app: _keypair() for app in APP_IDS}
PRIVATE_KEYS = {app: pem for app, (pem, _, _) in _KEYS.items()}
# The same keys already loaded. PyJWT signs with a PEM or a key object alike,
# but loading a PEM validates the RSA key (~25 ms), and the plane loads it on
# every JWT: the harness's apps in CI's shards sign with these instead
# (`harness.plane_keys`; test_github_apps keeps the PEM path).
SIGNING_KEYS = {app: key for app, (_, _, key) in _KEYS.items()}


@dataclasses.dataclass
class Installation:
    id: int
    app: str
    account: dict[str, Any]
    repos: list[dict[str, Any]]
    selection: str = "selected"
    # The granted permissions (only `actions` is enforced, on a rerun).
    permissions: dict[str, str] = dataclasses.field(default_factory=dict)
    # A suspended installation's token mints answer 403, as on github.com.
    suspended: bool = False


class FakeGitHub(
    PlaneEndpoints,
    LinkEndpoints,
    ActionsEndpoints,
    BoardAdminEndpoints,
    ContentsEndpoints,
    GitTreeEndpoints,
    RefEndpoints,
):
    def __init__(self) -> None:
        self.down = False
        self.enforce_repository_scope = False
        self.token_repositories: dict[str, list[int] | None] = {}
        self.runner_version: str | None = "0.2.3"
        self.index_body: bytes | None = None
        self.index_requests = 0
        self.installations: dict[int, Installation] = {}
        self.org_accounts: dict[str, dict[str, Any]] = {}
        self.users: dict[str, dict[str, Any]] = {}  # login → user
        self.memberships: dict[tuple[str, str], dict[str, str]] = {}
        self.boards: dict[tuple[str, int], dict[str, Any]] = {}
        self.codes: dict[str, str] = {}  # code → login
        self.user_tokens: dict[str, str] = {}  # token → login
        self.revoked: list[str] = []
        self.minted: list[dict[str, Any]] = []
        self.inst_tokens: dict[str, int] = {}  # token → installation id
        self.requests: list[tuple[str, str]] = []
        self.request_bearers: list[tuple[str, str, str | None]] = []
        # App webhook-delivery metadata and accepted redelivery requests.
        self.hook_deliveries: dict[str, list[dict[str, Any]]] = {
            app: [] for app in APP_IDS
        }
        self.hook_redeliveries: list[tuple[str, int]] = []
        self.hook_delivery_errors = 0
        self.hook_delivery_error_status = 503
        self.hook_redelivery_errors = 0
        self.hook_redelivery_error_status = 503
        self.issues: dict[tuple[str, int], dict[str, Any]] = {}
        # Issue title → the status its creation answers (nothing created).
        self.issue_create_errors: dict[str, int] = {}
        # Best-effort assignee writes: named logins can be dropped, and one
        # issue can refuse the request without affecting its create or card.
        self.unassignable_logins: set[str] = set()
        self.issue_assignee_errors: dict[tuple[str, int], int] = {}
        self.issue_assignee_non_json = False
        # (repo, ref, path) → text, or raw bytes served as they are.
        self.files: dict[tuple[str, str, str], str | bytes] = {}
        # (repo, ref, path) → the status a contents read of it answers.
        # A status, or a whole response (headers and body of a refusal).
        self.file_errors: dict[tuple[str, str, str], int | httpx.Response] = {}
        # Every contents read as (repo, ref, path), in order.
        self.content_reads: list[tuple[str, str, str]] = []
        # Contents writes (`fake_contents`): each one, and refusals by key.
        self.content_writes: list[dict[str, Any]] = []
        self.content_write_errors: dict[tuple[str, str, str], Any] = {}
        self.content_write_non_json_once: set[tuple[str, str, str]] = set()
        self.scaffold_corrupt = False
        self.git_trees: dict[str, dict] = {}
        self.git_commits: dict[str, dict] = {}
        self.git_blobs: dict[str, bytes] = {}
        self.fail_tree_ref_updates = 0
        # (repo, ref) → the blob paths of its whole tree (`git/trees`; a
        # non-recursive read answers the top level), and repo → the status
        # (or whole response) every tree read of it answers instead.
        self.trees: dict[tuple[str, str], list[str]] = {}
        self.tree_errors: dict[str, int | httpx.Response] = {}
        self.repo_private: dict[str, bool] = {}  # repo → visibility on GitHub
        self.repo_default_branch: dict[str, str] = {}  # repo → branch on GitHub
        # Old repository names redirect by stable id before GitHub checks the
        # installation's current-name grant; named metadata reads may fail.
        self.repo_moved: dict[str, int] = {}
        self.repo_meta_errors: dict[str, int] = {}
        # Pull requests: payloads, changed files, reviews, issue comments,
        # compare results, and every write with the App that made it.
        self.pulls: dict[tuple[str, int], dict[str, Any]] = {}
        self.pull_files: dict[tuple[str, int], list[str]] = {}
        self.reviews: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.commits: dict[tuple[str, str], dict[str, Any]] = {}
        self.review_comments_by_review: dict[tuple[str, int], list[dict]] = {}
        self.review_comment_errors: dict[tuple[str, int], int] = {}
        self.comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.compares: dict[tuple[str, str, str], dict[str, Any]] = {}
        # (repo, branch) → the branch's activity, newest first (`/activity`).
        self.activity: dict[tuple[str, str], list[dict[str, Any]]] = {}
        # Commits a head lacks from its base *branch* (a compare whose base is
        # a branch name, not a commit): unlisted heads are up to date.
        self.behind: dict[tuple[str, str], int] = {}
        self.review_comments: dict[tuple[str, int], dict[str, Any]] = {}
        self.issue_comment_by_id: dict[tuple[str, int], dict[str, Any]] = {}
        self.check_runs: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.workflow_runs: dict[tuple[str, int], dict[str, Any]] = {}
        self.reruns_down = False  # rerun-failed-jobs answers 503 (nothing applied)
        self.fail_rerun_after: int | None = None  # 503 once N reruns applied
        self.threads: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.branches: set[tuple[str, str]] = set()
        self.branch_non_json: set[tuple[str, str]] = set()
        self.branch_heads: dict[tuple[str, str], str] = {}  # (repo, branch) → sha
        self.pull_list: dict[str, list[dict[str, Any]]] = {}  # repo → closed PRs
        self.writes: list[dict[str, Any]] = []
        self.fail_writes: int = 0  # next N writes answer 503 (after applying)
        self.fail_pull_creates: int = 0  # next N PR creates apply, then answer 503
        self.pull_list_non_json = False
        # Commit statuses, reactions and created issues by the plane.
        self.statuses: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.status_denied = False  # status writes answer 403 (nothing applied)
        self.reactions: list[dict[str, Any]] = []
        # Org boards: (org, number) → cards; fields are the core's contract.
        self.board_cards: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.board_fields = {
            "status": ["Todo", "In Progress", "Ready for Review", "Blocked", "Done"],
            "priority": ["P0", "P1", "P2", "P3"],
        }
        self.graphql_writes: list[dict[str, Any]] = []
        # (org, number) → Status/Priority as the provisioning read sees them
        # (`fake_boardadmin`); a board without an entry has the full set.
        self.field_sets: dict[tuple[str, int], dict[str, Any]] = {}
        self.fail_board_reads = 0  # next N board reads answer a GraphQL error
        # Board writes answering a GraphQL error: add/delete/status/priority.
        self.fail_board_writes: set[str] = set()
        # Provisioning ops answering data without the written node.
        self.hollow_board_writes: set[str] = set()
        # (repo, issue) cards a lagging read leaves out: "listing", "issue".
        self.read_lag: dict[str, set[tuple[str, int]]] = {
            "listing": set(),
            "issue": set(),
        }
        self.labels: dict[str, dict[str, dict[str, Any]]] = {}  # repo → name → label
        self.label_writes: list[dict[str, Any]] = []
        # repo → the response its `RepoLabels` read answers instead.
        self.label_errors: dict[str, httpx.Response] = {}
        self.dependencies: dict[tuple[str, int], list[dict[str, Any]]] = {}
        # (repo, issue) → its body's versions (`edit_issue_body`).
        self.body_edits: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.rollups: dict[tuple[str, int], list[dict[str, Any]]] = {}
        # The default PR head rollup's one check (`fake_plane._rollup`).
        self.default_conclusion = "SUCCESS"
        self.timelines: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.permissions: dict[tuple[str, str], str] = {}
        self.parents: dict[tuple[str, int], dict[str, Any]] = {}
        self.subs: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.push_before_ref_update: dict[tuple[str, str], str] = {}
        self.graphql_remaining = 5000
        # Native issue ↔ PR links live in each pull's `closes` (the issue's
        # Linked pull requests). The next N link reads come back truncated;
        # the next N link mutations apply but answer 503 (an ambiguous
        # outcome); `link_denied` refuses them (FORBIDDEN, nothing applied);
        # `null_link_nodes` adds an unreadable (null) linked PR to every read.
        self.partial_link_reads = 0
        self.null_link_nodes = False
        self.ambiguous_links = 0
        self.link_denied = False
        self.link_reads = 0
        self.rules: dict[tuple[str, str], list[dict[str, Any]]] = {}
        # Organisation repositories created through `POST /orgs/{org}/repos`;
        # `auto_add_created` also lists one on the creating installation, and
        # `fail_repo_create` answers creation with that status; `repo_creates`
        # keeps each creation's request body.
        self.org_repos: dict[str, list[dict[str, Any]]] = {}
        self.repo_creates: list[dict[str, Any]] = []
        self.token_permissions: dict[str, dict[str, str]] = {}
        self.auto_add_created = False
        self.fail_repo_create: int | None = None
        self._n = itertools.count(1)

    # ── fixtures ─────────────────────────────────────────────────────────────

    def add_user(self, login: str, user_id: int) -> dict[str, Any]:
        user = {
            "id": user_id,
            "login": login,
            "name": login.title(),
            "avatar_url": None,
        }
        self.users[login] = user
        return user

    def add_installation(
        self, installation_id: int, app: str, account: dict[str, Any], repos: list[dict]
    ) -> Installation:
        inst = Installation(installation_id, app, account, repos)
        self.installations[installation_id] = inst
        if account.get("type") == "Organization":
            self.org_accounts[account["login"]] = account
        return inst

    def add_org(self, account: dict[str, Any]) -> None:
        self.org_accounts[account["login"]] = account

    def set_role(
        self, org: str, login: str, role: str | None, state: str = "active"
    ) -> None:
        if role is None:
            self.memberships.pop((org, login), None)
        else:
            self.memberships[(org, login)] = {"role": role, "state": state}

    def add_board(
        self,
        org: str,
        number: int,
        node_id: str,
        closed: bool = False,
        status_options: list[str] | None = None,
        priority_options: list[str] | None = None,
    ) -> None:
        self.boards[(org, number)] = {
            "id": node_id,
            "title": f"{org} #{number}",
            "closed": closed,
        }
        self.field_sets.pop((org, number), None)
        if status_options is not None or priority_options is not None:
            self.set_board_fields(org, number, status_options, priority_options)

    def add_workflow_run(
        self, repo: str, run_id: int, head_sha: str, status: str, conclusion: str | None
    ) -> dict[str, Any]:
        run = {
            "id": run_id,
            "head_sha": head_sha,
            "status": status,
            "conclusion": conclusion,
            "run_attempt": 1,
        }
        self.workflow_runs[(repo, run_id)] = run
        return run

    def issue_code(self, login: str) -> str:
        code = f"code-{next(self._n)}"
        self.codes[code] = login
        return code

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    # ── dispatch ─────────────────────────────────────────────────────────────

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if str(url) == INDEX and request.method == "GET":
            return self._index()
        self.requests.append((request.method, url.path))
        if self.down:
            return httpx.Response(503, json={"message": "unavailable"})
        auth = request.headers.get("authorization", "")
        bearer = auth[7:] if auth.startswith("Bearer ") else None
        self.request_bearers.append((request.method, url.path, bearer))
        path, method = url.path, request.method
        base = f"{url.scheme}://{url.host}"
        if base == WEB and path == "/login/oauth/access_token" and method == "POST":
            return self._exchange(request)
        if base != API:
            return httpx.Response(404)
        if path == "/rate_limit" and method == "GET":
            return httpx.Response(
                200,
                json={"resources": {"graphql": {"remaining": self.graphql_remaining}}},
            )
        if path == "/user" and method == "GET":
            return self._user(bearer)
        if path == "/user/installations":
            return self._user_installations(bearer)
        if path == "/user/memberships/orgs":
            return self._user_memberships(bearer)
        if path.startswith("/applications/") and method == "DELETE":
            token = json.loads(request.content)["access_token"]
            self.revoked.append(token)
            self.user_tokens.pop(token, None)
            return httpx.Response(204)
        if path.startswith("/app/installations/") and path.endswith("/access_tokens"):
            return self._mint(int(path.split("/")[3]), bearer, request)
        if path == "/app/hook/deliveries" and method == "GET":
            return self._hook_delivery_list(bearer, url)
        if path.startswith("/app/hook/deliveries/") and path.endswith("/attempts"):
            return self._hook_redeliver(bearer, int(path.split("/")[4]))
        if path.startswith("/app/installations/") and method == "GET":
            return self._app_installation(int(path.split("/")[3]), bearer)
        if path.startswith("/orgs/") and "/memberships/" in path:
            _, _, org, _, login = path.split("/")
            return self._membership(org, login, bearer)
        if path.startswith("/orgs/") and path.endswith("/installation"):
            return self._org_installation(path.split("/")[2], bearer)
        if path == "/installation/repositories":
            return self._installation_repos(bearer, url)
        if path.startswith("/orgs/") and path.endswith("/repos") and method == "POST":
            return self._repo_create(bearer, path.split("/")[2], request)
        written = self._contents(method, path, url, bearer, request)
        if written is not None:
            return written
        runs = self._actions_runs(method, path, url, bearer)
        if runs is not None:
            return runs
        trees = self._git_trees(method, path, bearer, request)
        if trees is not None:
            return trees
        refs = self._refs(method, path, bearer, request)
        if refs is not None:
            return refs
        extra = self._plane_route(method, path, url, bearer, request)
        if extra is not None:
            return extra
        if path.startswith("/repos/") and (
            path.endswith("/reactions") or "/reactions/" in path
        ):
            if method == "POST":
                return self._reaction_write(
                    bearer, path, json.loads(request.content or b"{}")
                )
            return self._reactions_read(bearer, path, method)
        if path.startswith("/repos/") and "/pulls/comments/" in path:
            return self._by_id(bearer, path, self.review_comments)
        if (
            path.startswith("/repos/")
            and "/issues/comments/" in path
            and method == "PATCH"
        ):
            return self._issue_patch(bearer, path, json.loads(request.content or b"{}"))
        if path.startswith("/repos/") and "/issues/comments/" in path:
            return self._by_id(bearer, path, self.issue_comment_by_id)
        if path.startswith("/repos/") and path.endswith("/check-runs"):
            parts = path.split("/")
            if self._authorised(bearer, f"{parts[2]}/{parts[3]}") is None:
                return httpx.Response(404)
            runs = self.check_runs.get((f"{parts[2]}/{parts[3]}", parts[5]), [])
            return httpx.Response(
                200, json={"total_count": len(runs), "check_runs": runs}
            )
        if path.startswith("/repos/") and "/branches/" in path and method == "GET":
            parts = path.split("/")
            repo = f"{parts[2]}/{parts[3]}"
            if self._authorised(bearer, repo) is None:
                return httpx.Response(404)
            branch = "/".join(parts[5:])
            if (repo, branch) in self.branch_non_json:
                return httpx.Response(200, content=b"not json")
            if (repo, branch) in self.branch_heads:
                sha = self.branch_heads[(repo, branch)]
                return httpx.Response(
                    200, json={"name": branch, "commit": {"sha": sha}}
                )
            if (repo, branch) in self.branches:
                return httpx.Response(
                    200, json={"name": branch, "commit": {"sha": "a" * 40}}
                )
            return httpx.Response(404, json={"message": "Branch not found"})
        if path.startswith("/repos/") and path.endswith("/pulls") and method == "GET":
            parts = path.split("/")
            repo = f"{parts[2]}/{parts[3]}"
            if self._authorised(bearer, repo) is None:
                return httpx.Response(404)
            if self.pull_list_non_json:
                return httpx.Response(200, text="not json")
            head = url.params.get("head", "")
            if url.params.get("state") == "open":
                listed = [
                    p
                    for (r, _n), p in sorted(self.pulls.items())
                    if r == repo and p["state"] == "open"
                ]
            elif url.params.get("state") == "all" and url.params.get("sort"):
                # The reap planner's newest-first listing (spec 306).
                listed = [
                    p for (r, _n), p in sorted(self.pulls.items()) if r == repo
                ] + self.pull_list.get(repo, [])
            else:
                listed = self.pull_list.get(repo, [])
            return httpx.Response(
                200,
                json=[
                    p
                    for p in listed
                    if not head or f"{repo.split('/')[0]}:{p['head']['ref']}" == head
                ],
            )
        if path.startswith("/repos/") and path.endswith("/pulls") and method == "POST":
            return self._pull_create(bearer, path, request)
        if path.startswith("/repos/") and "/pulls/" in path and method == "PATCH":
            return self._pull_patch(bearer, path, request)
        if path.startswith("/repos/") and "/pulls" in path and method == "GET":
            return self._pull_read(bearer, path, url)
        if path.startswith("/repos/") and "/compare/" in path and method == "GET":
            return self._compare(bearer, path)
        if (
            path.startswith("/repos/")
            and path.endswith("/activity")
            and method == "GET"
        ):
            return self._activity(bearer, path, url)
        if (
            path.startswith("/repos/")
            and path.endswith("/comments")
            and "/issues/" in path
            and method == "GET"
        ):
            return self._comments_read(bearer, path, url)
        if path.startswith("/repos/") and "/labels/" in path and method == "DELETE":
            return self._label_delete(bearer, path)
        if (
            path.startswith("/repos/")
            and path.endswith("/labels")
            and path.count("/") == 4
        ):
            return self._repo_label(bearer, path, method, request)
        if path.startswith("/repos/") and "/labels/" in path and method == "PATCH":
            return self._repo_label(bearer, path, method, request)
        if path.startswith("/repos/") and "/dependencies/blocked_by" in path:
            return self._dependencies(bearer, path, method, request)
        if (
            path.startswith("/repos/")
            and path.endswith("/reactions")
            and method == "GET"
        ) or (
            path.startswith("/repos/") and "/reactions/" in path and method == "DELETE"
        ):
            return self._reactions_read(bearer, path, method)
        if path.startswith("/repos/") and path.endswith("/issues") and method == "GET":
            return self._issue_list(bearer, path, url)
        if path.startswith("/repos/") and method == "PATCH":
            return self._issue_patch(bearer, path, json.loads(request.content or b"{}"))
        if (
            path.startswith("/repos/")
            and "/commits/" in path
            and path.endswith("/status")
            and method == "GET"
        ):
            return self._status_read(bearer, path)
        if path.startswith("/repos/") and "/commits/" in path and method == "GET":
            parts = path.split("/")
            repo, sha = f"{parts[2]}/{parts[3]}", parts[5]
            if self._authorised(bearer, repo) is None:
                return httpx.Response(404, json={"message": "Not Found"})
            found = self.commits.get((repo, sha))
            return (
                httpx.Response(200, json=found)
                if found is not None
                else httpx.Response(404, json={"message": "Not Found"})
            )
        if path.startswith("/repos/") and "/statuses/" in path and method == "POST":
            return self._status_write(
                bearer, path, json.loads(request.content or b"{}")
            )
        if path.startswith("/repos/") and path.endswith("/reactions"):
            return self._reaction_write(
                bearer, path, json.loads(request.content or b"{}")
            )
        if path.startswith("/repos/") and path.endswith("/issues") and method == "POST":
            return self._issue_create(
                bearer, path, json.loads(request.content or b"{}")
            )
        if path.startswith("/repos/") and method == "POST":
            return self._repo_write(bearer, path, json.loads(request.content or b"{}"))
        if path.startswith("/repos/") and method == "GET":
            return self._repo_read(bearer, path, url)
        if path == "/graphql" and "markPullRequestReadyForReview" in json.loads(
            request.content
        ).get("query", ""):
            return self._mark_ready(bearer, json.loads(request.content))
        if path == "/graphql" and "reviewThreads" in json.loads(request.content).get(
            "query", ""
        ):
            return self._threads(bearer, json.loads(request.content))
        if path == "/graphql":
            body = json.loads(request.content)
            query = body.get("query", "")
            if "query BoardView" in query:
                return self._board_view(bearer, body)
            if "query RepoLabels" in query:
                return self._label_presence(bearer, body)
            if "query RepoNodeId" in query or "updateRefs(" in query:
                return self._refs_graphql(bearer, body)
            board_read = (
                "BoardMeta",
                "BoardItems",
                "query IssueProjectItems",
                "query BoardItemStatus",
                "query BoardFields",
            )
            if self.fail_board_reads and any(q in query for q in board_read):
                self.fail_board_reads -= 1
                return httpx.Response(
                    200, json={"data": None, "errors": [{"type": "FORBIDDEN"}]}
                )
            if any(
                q in query
                for q in (
                    "query OrgNodeId",
                    "query BoardFields",
                    "createProjectV2(",
                    "createProjectV2Field(",
                    "updateProjectV2Field(",
                )
            ):
                return self._board_admin(bearer, body)
            if "query IssueProjectItems" in query:
                return self._issue_project_items(bearer, body)
            if "query BoardItemStatus" in query:
                return self._item_status(bearer, body)
            if "BoardMeta" in query or "BoardItems" in query:
                return self._board_read(bearer, body)
            if "query Rollup" in query or "query PullDetail" in query:
                return self._pull_graphql(bearer, body)
            if "query IssueBodyEdits" in query:
                return self._body_edits(bearer, body)
            if "query IssueDetails" in query or "query RefStates" in query:
                return self._issue_graphql(bearer, body)
            if "query OpenPullRequests" in query:
                return self._open_pulls(bearer, body)
            if "query NativeLinks" in query:
                return self._native_links(bearer, body)
            if "addCloseIssueReferences" in query:
                return self._link_write(bearer, body)
            if "enablePullRequestAutoMerge" in query:
                return self._arm(bearer, body)
            if "disablePullRequestAutoMerge" in query:
                return self._disarm(bearer, body)
            if (
                "updateProjectV2ItemFieldValue" in query
                or "addProjectV2ItemById" in query
                or "deleteProjectV2Item" in query
            ):
                return self._board_write(bearer, body)
            return self._graphql(bearer, body)
        return httpx.Response(404, json={"message": "Not Found"})

    # ── handlers ─────────────────────────────────────────────────────────────

    def _index(self) -> httpx.Response:
        self.index_requests += 1
        if self.index_body is not None:
            return httpx.Response(200, content=self.index_body)
        if self.runner_version is None:
            return httpx.Response(503, json={"message": "unavailable"})
        return httpx.Response(200, json={"info": {"version": self.runner_version}})

    def _exchange(self, request: httpx.Request) -> httpx.Response:
        form = urllib.parse.parse_qs(request.content.decode())
        login = self.codes.pop(form.get("code", [""])[0], None)
        if login is None:
            return httpx.Response(200, json={"error": "bad_verification_code"})
        token = f"gho_user_{next(self._n)}"
        self.user_tokens[token] = login
        return httpx.Response(200, json={"access_token": token, "token_type": "bearer"})

    def _user(self, bearer: str | None) -> httpx.Response:
        login = self.user_tokens.get(bearer or "")
        if login is None:
            return httpx.Response(401)
        return httpx.Response(200, json=self.users[login])

    def _user_installations(self, bearer: str | None) -> httpx.Response:
        login = self.user_tokens.get(bearer or "")
        if login is None:
            return httpx.Response(401)
        visible = [
            {"id": i.id, "account": i.account, "app_slug": f"autop-{i.app}"}
            for i in self.installations.values()
            if i.app == "atc"
            and (
                (i.account["type"] == "User" and i.account["login"] == login)
                or (i.account["login"], login) in self.memberships
            )
        ]
        return httpx.Response(
            200, json={"total_count": len(visible), "installations": visible}
        )

    def _user_memberships(self, bearer: str | None) -> httpx.Response:
        login = self.user_tokens.get(bearer or "")
        if login is None:
            return httpx.Response(401)
        return httpx.Response(
            200,
            json=[
                {**membership, "organization": account}
                for (org, user), membership in self.memberships.items()
                if user == login and (account := self.org_accounts.get(org)) is not None
            ],
        )

    def _org_installation(self, org: str, bearer: str | None) -> httpx.Response:
        app = self._jwt_app(bearer or "")
        if app is None:
            return httpx.Response(401)
        inst = next(
            (
                i
                for i in reversed(list(self.installations.values()))
                if i.app == app and i.account["login"].lower() == org.lower()
            ),
            None,
        )
        return self._app_installation(inst.id, bearer) if inst else httpx.Response(404)

    def _mint(
        self, installation_id: int, bearer: str | None, request
    ) -> httpx.Response:
        inst = self.installations.get(installation_id)
        if inst is None or bearer is None:
            return httpx.Response(404)
        app = self._jwt_app(bearer)
        if app is None:
            return httpx.Response(401, json={"message": "bad JWT"})
        if app != inst.app:
            return httpx.Response(404)
        if inst.suspended:
            return httpx.Response(403, json={"message": "installation suspended"})
        body = json.loads(request.content) if request.content else {}
        token = f"ghs_{installation_id}_{next(self._n)}"
        self.inst_tokens[token] = installation_id
        self.token_repositories[token] = body.get("repository_ids")
        if "permissions" in body:
            self.token_permissions[token] = dict(body.get("permissions") or {})
        self.minted.append({"installation_id": installation_id, **body})
        expires = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
        return httpx.Response(
            201,
            json={
                "token": token,
                "expires_at": expires.isoformat().replace("+00:00", "Z"),
                "permissions": body.get("permissions") or {"metadata": "read"},
            },
        )

    def _hook_delivery_list(self, bearer: str | None, url: httpx.URL) -> httpx.Response:
        app = self._jwt_app(bearer or "")
        if app is None:
            return httpx.Response(401)
        if self.hook_delivery_errors:
            self.hook_delivery_errors -= 1
            return httpx.Response(self.hook_delivery_error_status)
        per_page = min(int(url.params.get("per_page", "30")), 100)
        offset = int(url.params.get("cursor", "0"))
        deliveries = self.hook_deliveries[app]
        page = deliveries[offset : offset + per_page]
        headers = {}
        if offset + per_page < len(deliveries):
            next_url = f"{API}/app/hook/deliveries?per_page={per_page}&cursor={offset + per_page}"
            headers["link"] = f'<{next_url}>; rel="next"'
        return httpx.Response(200, json=page, headers=headers)

    def _hook_redeliver(self, bearer: str | None, delivery_id: int) -> httpx.Response:
        app = self._jwt_app(bearer or "")
        if app is None:
            return httpx.Response(401)
        if self.hook_redelivery_errors:
            self.hook_redelivery_errors -= 1
            return httpx.Response(self.hook_redelivery_error_status)
        if not any(
            int(item["id"]) == delivery_id for item in self.hook_deliveries[app]
        ):
            return httpx.Response(404)
        self.hook_redeliveries.append((app, delivery_id))
        return httpx.Response(202)

    @staticmethod
    def _jwt_app(bearer: str) -> str | None:
        # As on github.com: `iss` names the App and its public key verifies
        # the JWT.
        try:
            iss = jwt.decode(bearer, options={"verify_signature": False}).get("iss")
            app = next(a for a, app_id in APP_IDS.items() if app_id == iss)
            jwt.decode(bearer, _KEYS[app][1], algorithms=["RS256"])
        except (jwt.PyJWTError, StopIteration):
            return None
        return app

    def _app_installation(
        self, installation_id: int, bearer: str | None
    ) -> httpx.Response:
        """`GET /app/installations/{id}`: another App's installation is
        simply not found; a suspended one still answers, with `suspended_at`."""
        inst = self.installations.get(installation_id)
        if inst is None or bearer is None:
            return httpx.Response(404)
        app = self._jwt_app(bearer)
        if app is None:
            return httpx.Response(401, json={"message": "bad JWT"})
        if app != inst.app:
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "id": inst.id,
                "account": inst.account,
                "repository_selection": inst.selection,
                "permissions": inst.permissions,
                "suspended_at": "2026-10-09T00:00:00Z" if inst.suspended else None,
            },
        )

    def _installation_for(self, bearer: str | None) -> Installation | None:
        installation_id = self.inst_tokens.get(bearer or "")
        return self.installations.get(installation_id) if installation_id else None

    def _membership(self, org: str, login: str, bearer: str | None) -> httpx.Response:
        inst = self._installation_for(bearer)
        if inst is None or inst.app != "atc" or inst.account["login"] != org:
            return httpx.Response(404)
        membership = self.memberships.get((org, login))
        if membership is None:
            return httpx.Response(404)
        return httpx.Response(200, json={**membership, "user": {"login": login}})

    def _installation_repos(self, bearer: str | None, url: httpx.URL) -> httpx.Response:
        inst = self._installation_for(bearer)
        if inst is None:
            return httpx.Response(401)
        page = int(url.params.get("page", "1"))
        per = int(url.params.get("per_page", "30"))
        chunk = inst.repos[(page - 1) * per : page * per]
        return httpx.Response(
            200,
            json={
                "total_count": len(inst.repos),
                "repository_selection": inst.selection,
                "repositories": chunk,
            },
        )

    def _repo_create(self, bearer: str | None, org: str, request) -> httpx.Response:
        inst = self._installation_for(bearer)
        if inst is None or inst.account["login"] != org:
            return httpx.Response(404, json={"message": "Not Found"})
        if self.token_permissions.get(bearer or "", {}).get("administration") != (
            "write"
        ):
            return httpx.Response(403, json={"message": "Resource not accessible"})
        if self.fail_repo_create is not None:
            return httpx.Response(self.fail_repo_create, json={"message": "failed"})
        body = json.loads(request.content)
        self.repo_creates.append(body)
        full_name = f"{org}/{body['name']}"
        known = self.org_repos.get(org, []) + [
            r for i in self.installations.values() for r in i.repos
        ]
        if any(r["full_name"] == full_name for r in known):
            message = "name already exists on this account"
            return httpx.Response(422, json={"message": message})
        repo_id = 90000 + next(self._n)
        repo = {"id": repo_id, "node_id": f"R_{repo_id}", "full_name": full_name}
        # Public unless asked otherwise; here a default branch only when
        # `auto_init` gives the repository its first commit.
        repo |= {"private": bool(body.get("private", False)), "archived": False}
        repo["default_branch"] = "main" if body.get("auto_init") else None
        self.org_repos.setdefault(org, []).append(repo)
        if self.auto_add_created:
            inst.repos.append(repo)
        return httpx.Response(201, json=repo)

    def _repo_read(
        self, bearer: str | None, path: str, url: httpx.URL
    ) -> httpx.Response:
        """Issues and file contents, readable only with a token of an
        installation on the repo's own account."""
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        if (
            repo == "autop-dev/skills"
            and len(parts) >= 6
            and parts[4] == "contents"
            and url.params.get("ref") == SCAFFOLD_REF
        ):
            name = "/".join(parts[5:])
            prefix = "templates/control-repo/"
            if name == prefix + "manifest.json":
                manifest = {
                    "version": 1,
                    "files": {
                        filename: {
                            "sha256": hashlib.sha256(text.encode()).hexdigest(),
                            "mode": "copy",
                        }
                        for filename, text in SCAFFOLD_FILES.items()
                    },
                }
                return httpx.Response(200, text=json.dumps(manifest))
            text = SCAFFOLD_FILES.get(name.removeprefix(prefix))
            if text is not None and name.startswith(prefix):
                if self.scaffold_corrupt and name.endswith("specs/README.md"):
                    text += "corrupt\n"
                return httpx.Response(200, content=text.encode())
            return httpx.Response(404)
        if self._authorised(bearer, repo) is None:
            return httpx.Response(404, json={"message": "Not Found"})
        if len(parts) == 4:
            return httpx.Response(
                200,
                json={
                    "full_name": repo,
                    "default_branch": self.repo_default_branch.get(repo, "main"),
                },
            )
        permissions = self.token_permissions.get(bearer or "")
        if (
            permissions is not None
            and permissions.get("issues") in {"read", "write"}
            and permissions.get("pull_requests") not in {"read", "write"}
            and len(parts) in {6, 7}
            and parts[4] == "issues"
            and (repo, int(parts[5])) in self.pulls
            and (len(parts) == 6 or parts[6] == "parent")
        ):
            return httpx.Response(
                403, json={"message": "Resource not accessible by integration"}
            )
        if len(parts) == 6 and parts[4] == "issues":
            found = self.issues.get((repo, int(parts[5])))
            pull = self.pulls.get((repo, int(parts[5])))
            if found is None and pull is not None:
                # As on GitHub: a PR has an issue view (labels, state).
                found = {
                    "number": pull["number"],
                    "state": pull["state"],
                    "labels": pull["labels"],
                    "body": pull.get("body"),
                    "pull_request": {
                        "url": f"{API}/repos/{repo}/pulls/{pull['number']}"
                    },
                }
            if not found:
                return httpx.Response(404)
            # As on GitHub: an issue always carries its (possibly empty) labels.
            payload = {"labels": [], **found}
            parent = self.parents.get((repo, int(parts[5])))
            if parent is not None:
                parent_repo = parent.get("repository_url") or f"{API}/repos/{repo}"
                payload.setdefault(
                    "parent_issue_url",
                    f"{parent_repo}/issues/{parent.get('number')}",
                )
            return httpx.Response(200, json=payload)
        if len(parts) == 7 and parts[4:6] == ["git", "trees"]:
            return self._tree(repo, urllib.parse.unquote(parts[6]), url)
        if len(parts) >= 6 and parts[4] == "contents":
            key = (repo, url.params.get("ref", ""), "/".join(parts[5:]))
            self.content_reads.append(key)
            if key in self.file_errors:
                error = self.file_errors[key]
                if isinstance(error, httpx.Response):
                    return error
                return httpx.Response(error)
            text = self.files.get(key)
            if isinstance(text, bytes):
                return httpx.Response(200, content=text)
            return (
                httpx.Response(200, text=text)
                if text is not None
                else httpx.Response(404)
            )
        return httpx.Response(404)

    def _tree(self, repo: str, ref: str, url: httpx.URL) -> httpx.Response:
        if repo in self.tree_errors:
            error = self.tree_errors[repo]
            if isinstance(error, httpx.Response):
                return error
            return httpx.Response(error)
        paths = self.trees.get((repo, ref))
        if paths is None:
            return httpx.Response(404, json={"message": "Not Found"})
        if url.params.get("recursive") != "1":
            paths = [p for p in paths if "/" not in p]
        tree = [{"path": p, "type": "blob", "mode": "100644"} for p in paths]
        return httpx.Response(200, json={"sha": "t", "tree": tree, "truncated": False})

    def _graphql(self, bearer: str | None, body: dict[str, Any]) -> httpx.Response:
        inst = self._installation_for(bearer)
        if inst is None:
            return httpx.Response(401)
        variables = body.get("variables") or {}
        org, number = variables.get("org"), variables.get("number")
        board = self.boards.get((org, number))
        if inst.app != "atc" or inst.account["login"] != org or board is None:
            return httpx.Response(
                200,
                json={
                    "data": {"organization": {"projectV2": None}},
                    "errors": [{"type": "NOT_FOUND", "message": "not found"}],
                },
            )
        return httpx.Response(
            200, json={"data": {"organization": {"projectV2": board}}}
        )

    def _issue_project_items(self, bearer: str | None, body: dict[str, Any]):
        """An issue's node id and its items on the fake boards (a card added
        by `addProjectV2ItemById` included)."""
        variables = body.get("variables") or {}
        repo = f"{variables.get('owner')}/{variables.get('name')}"
        number = int(variables.get("number") or 0)
        issue = self.issues.get((repo, number))
        if self._authorised(bearer, repo) is None or issue is None:
            return httpx.Response(
                200,
                json={
                    "data": {"repository": {"issue": None}},
                    "errors": [{"type": "NOT_FOUND", "message": "not found"}],
                },
            )
        # The node id `addProjectV2ItemById` resolves back to this issue.
        node = issue.setdefault("node_id", f"I_{repo}_{number}")
        nodes = [
            {
                "id": card["id"],
                "project": {"id": self.boards[key]["id"]},
                "fieldValueByName": {"name": card["status"]}
                if card.get("status")
                else None,
            }
            for key, cards in self.board_cards.items()
            if key in self.boards
            for card in cards
            if (card["repo"], card["number"], card.get("type", "ISSUE"))
            == (repo, number, "ISSUE")
            and (repo, number) not in self.read_lag["issue"]
        ]
        start = int(variables.get("cursor") or 0)  # pages of 50, as asked
        more = len(nodes) > start + 50
        page = {"hasNextPage": more, "endCursor": str(start + 50) if more else None}
        items = {"nodes": nodes[start : start + 50], "pageInfo": page}
        issue_node = {"id": node, "projectItems": items}
        return httpx.Response(200, json={"data": {"repository": {"issue": issue_node}}})

    # ── pull requests ────────────────────────────────────────────────────────

    def add_pull(
        self,
        repo: str,
        number: int,
        *,
        sha: str,
        ref: str = "feat/x",
        base: str = "main",
        base_sha: str = "0" * 40,
        labels: tuple[str, ...] = ("autop",),
        body: str = "",
        draft: bool = False,
        state: str = "open",
        head_repo: str | None = None,
        files: list[str] | None = None,
    ) -> dict[str, Any]:
        pull = {
            "number": number,
            "node_id": f"PR_{number}",
            "state": state,
            "draft": draft,
            "title": f"PR {number}",
            "body": body,
            "labels": [{"name": name} for name in labels],
            "head": {
                "sha": sha,
                "ref": ref,
                "repo": {"full_name": head_repo or repo, "default_branch": "main"},
            },
            "base": {
                "sha": base_sha,
                "ref": base,
                "repo": {"full_name": repo, "default_branch": "main"},
            },
        }
        self.pulls[(repo, number)] = pull
        self.pull_files[(repo, number)] = list(files or ["app.py"])
        return pull

    def _page(self, items: list, url: httpx.URL) -> httpx.Response:
        page = int(url.params.get("page", "1"))
        per = int(url.params.get("per_page", "30"))
        return httpx.Response(200, json=items[(page - 1) * per : page * per])

    def _authorised(self, bearer: str | None, repo: str) -> Installation | None:
        inst = self._installation_for(bearer)
        if inst is None or inst.account["login"] != repo.split("/")[0]:
            return None
        scope = self.token_repositories.get(bearer or "")
        if (
            self.enforce_repository_scope
            and scope is not None
            and not any(
                r["full_name"].lower() == repo.lower() and r["id"] in scope
                for r in inst.repos
            )
        ):
            return None
        return inst

    def _issue_accessible(self, bearer: str | None, issue_id: int) -> bool:
        if not self.enforce_repository_scope:
            return True
        return any(
            issue.get("id") == issue_id and self._authorised(bearer, repo) is not None
            for (repo, _), issue in self.issues.items()
        )

    def _pull_read(self, bearer: str | None, path: str, url: httpx.URL):
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        if self._authorised(bearer, repo) is None:
            return httpx.Response(404, json={"message": "Not Found"})
        number = int(parts[5]) if len(parts) > 5 else 0
        pull = self.pulls.get((repo, number))
        if pull is None:
            return httpx.Response(404, json={"message": "Not Found"})
        if len(parts) == 6:
            return httpx.Response(200, json=pull)
        if parts[6] == "reviews" and len(parts) == 8:
            found = next(
                (
                    r
                    for r in self.reviews.get((repo, number), [])
                    if str(r["id"]) == parts[7]
                ),
                None,
            )
            return httpx.Response(200, json=found) if found else httpx.Response(404)
        if parts[6] == "reviews" and len(parts) == 9 and parts[8] == "comments":
            review_id = int(parts[7])
            if status := self.review_comment_errors.get((repo, review_id)):
                return httpx.Response(status, json={"message": "failed"})
            return self._page(
                self.review_comments_by_review.get((repo, review_id), []), url
            )
        if parts[6] == "files":
            files = [{"filename": f} for f in self.pull_files.get((repo, number), [])]
            return self._page(files, url)
        if parts[6] == "reviews":
            return self._page(self.reviews.get((repo, number), []), url)
        return httpx.Response(404)

    def _pull_patch(
        self, bearer: str | None, path: str, request: httpx.Request
    ) -> httpx.Response:
        parts = path.split("/")
        repo, number = f"{parts[2]}/{parts[3]}", int(parts[5])
        if self._authorised(bearer, repo) is None:
            return httpx.Response(404, json={"message": "Not Found"})
        pull = self.pulls.get((repo, number))
        if pull is None:
            return httpx.Response(404, json={"message": "Not Found"})
        body = json.loads(request.content or b"{}")
        if "base" in body:
            pull["base"]["ref"] = body["base"]
        return httpx.Response(200, json=pull)

    def _pull_create(self, bearer: str | None, path: str, request):
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        inst = self._authorised(bearer, repo)
        if inst is None:
            return httpx.Response(404, json={"message": "Not Found"})
        body = json.loads(request.content or b"{}")
        numbers = [number for (found, number) in self.pulls if found == repo]
        number = max(numbers, default=0) + 1
        head, base = str(body["head"]), str(body["base"])
        pull = {
            "id": 500_000 + number,
            "node_id": f"PR_{repo}_{number}",
            "number": number,
            "html_url": f"{WEB}/{repo}/pull/{number}",
            "title": body["title"],
            "body": body["body"],
            "state": "open",
            "draft": False,
            "labels": [],
            "user": {"login": self._bot(inst)},
            "head": {
                "ref": head,
                "sha": self.branch_heads.get((repo, head), ""),
                "repo": {"full_name": repo},
            },
            "base": {
                "ref": base,
                "sha": self.branch_heads.get((repo, base), ""),
                "repo": {"full_name": repo},
            },
        }
        self.pulls[(repo, number)] = pull
        self.writes.append(
            {
                "app": inst.app,
                "repo": repo,
                "number": number,
                "what": "create_pull",
                "body": body,
            }
        )
        if self.fail_pull_creates > 0:
            self.fail_pull_creates -= 1
            return httpx.Response(503, json={"message": "unavailable"})
        return httpx.Response(201, json=pull)

    def _comments_read(self, bearer: str | None, path: str, url: httpx.URL):
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        if self._authorised(bearer, repo) is None:
            return httpx.Response(404, json={"message": "Not Found"})
        return self._page(self.comments.get((repo, int(parts[5])), []), url)

    def _compare(self, bearer: str | None, path: str):
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        if self._authorised(bearer, repo) is None:
            return httpx.Response(404, json={"message": "Not Found"})
        base, _, head = path.split("/compare/", 1)[1].partition("...")
        found = self.compares.get((repo, base, head))
        if found is None and not _SHA_RE.fullmatch(base):
            found = {"behind_by": self.behind.get((repo, head), 0)}
        return httpx.Response(200, json=found) if found else httpx.Response(404)

    def _activity(self, bearer: str | None, path: str, url: httpx.URL):
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        if self._authorised(bearer, repo) is None:
            return httpx.Response(404, json={"message": "Not Found"})
        branch = str(url.params.get("ref") or "").removeprefix("refs/heads/")
        return httpx.Response(200, json=self.activity.get((repo, branch), []))

    def _bot(self, inst: Installation) -> str:
        return f"autop-{inst.app}[bot]"

    def _repo_write(self, bearer: str | None, path: str, body: dict[str, Any]):
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        inst = self._authorised(bearer, repo)
        if inst is None:
            return httpx.Response(404, json={"message": "Not Found"})
        number = int(parts[5])
        what = parts[6] if len(parts) > 6 else ""
        record = {
            "app": inst.app,
            "repo": repo,
            "number": number,
            "what": what,
            "body": body,
        }
        stamp = dt.datetime.now(dt.UTC).isoformat()
        user = {"login": self._bot(inst)}
        if parts[4] == "pulls" and what == "reviews":
            if inst.app != "reviewer":
                return httpx.Response(403, json={"message": "not a reviewer"})
            review = {
                "id": next(self._n),
                "user": user,
                "state": {
                    "APPROVE": "APPROVED",
                    "REQUEST_CHANGES": "CHANGES_REQUESTED",
                }.get(body.get("event"), "COMMENTED"),
                "body": body.get("body", ""),
                "commit_id": body.get("commit_id"),
                "submitted_at": stamp,
            }
            self.reviews.setdefault((repo, number), []).append(review)
            response = httpx.Response(200, json=review)
        elif parts[4] == "issues" and what == "comments":
            comment = {
                "id": next(self._n),
                "user": user,
                "body": body.get("body", ""),
                "created_at": stamp,
            }
            self.comments.setdefault((repo, number), []).append(comment)
            self.timelines.setdefault((repo, number), []).append(
                {**comment, "event": "commented"}
            )
            response = httpx.Response(201, json=comment)
        elif parts[4] == "issues" and what == "labels":
            if (repo, number) not in self.pulls and (repo, number) not in self.issues:
                return httpx.Response(404, json={"message": "Not Found"})
            added = set()
            for target in (
                self.pulls.get((repo, number)),
                self.issues.get((repo, number)),
            ):
                if target is None:
                    continue
                have = {label["name"] for label in target.setdefault("labels", [])}
                added.update(set(body.get("labels", [])) - have)
                target["labels"] += [
                    {"name": name}
                    for name in body.get("labels", [])
                    if name not in have
                ]
            for name in sorted(added):
                self.timelines.setdefault((repo, number), []).append(
                    {
                        "id": next(self._n),
                        "event": "labeled",
                        "label": {"name": name},
                        "actor": user,
                        "created_at": stamp,
                    }
                )
            pull = None
            if pull is not None:
                have = {label["name"] for label in pull["labels"]}
                pull["labels"] += [
                    {"name": name}
                    for name in body.get("labels", [])
                    if name not in have
                ]
            response = httpx.Response(200, json=[])
        elif parts[4] == "issues" and what == "assignees":
            issue = self.issues.get((repo, number))
            if issue is None:
                return httpx.Response(404, json={"message": "Not Found"})
            error = self.issue_assignee_errors.get((repo, number))
            if error is not None:
                return httpx.Response(error, json={"message": "assign failed"})
            accepted = [
                login
                for login in body.get("assignees", [])
                if str(login).casefold()
                not in {value.casefold() for value in self.unassignable_logins}
            ]
            issue["assignees"] = [{"login": login} for login in accepted]
            response = (
                httpx.Response(201, text="not json")
                if self.issue_assignee_non_json
                else httpx.Response(201, json=issue)
            )
        elif parts[4] == "pulls" and what == "requested_reviewers":
            for key, field, name in (
                ("reviewers", "requested_reviewer", "login"),
                ("team_reviewers", "requested_team", "slug"),
            ):
                for reviewer in body.get(key, []):
                    self.timelines.setdefault((repo, number), []).append(
                        {
                            "id": next(self._n),
                            "event": "review_requested",
                            "actor": user,
                            field: {name: reviewer},
                            "created_at": stamp,
                        }
                    )
            response = httpx.Response(201, json={})
        else:
            return httpx.Response(404)
        self.writes.append(record)
        if self.fail_writes > 0:
            # The write happened, the answer is lost: an ambiguous outage.
            self.fail_writes -= 1
            return httpx.Response(503, json={"message": "unavailable"})
        return response

    def _mark_ready(self, bearer: str | None, body: dict[str, Any]):
        inst = self._installation_for(bearer)
        if inst is None:
            return httpx.Response(401)
        node = (body.get("variables") or {}).get("id")
        for (repo, _number), pull in self.pulls.items():
            if pull["node_id"] == node and inst.account["login"] == repo.split("/")[0]:
                pull["draft"] = False
                self.writes.append(
                    {
                        "app": inst.app,
                        "repo": repo,
                        "number": pull["number"],
                        "what": "ready",
                        "body": {},
                    }
                )
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "markPullRequestReadyForReview": {
                                "pullRequest": {"isDraft": False}
                            }
                        }
                    },
                )
        return httpx.Response(
            200, json={"data": None, "errors": [{"type": "NOT_FOUND"}]}
        )

    def _by_id(self, bearer: str | None, path: str, table: dict) -> httpx.Response:
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        if self._authorised(bearer, repo) is None:
            return httpx.Response(404)
        found = table.get((repo, int(parts[-1])))
        return httpx.Response(200, json=found) if found else httpx.Response(404)

    def _threads(self, bearer: str | None, body: dict[str, Any]) -> httpx.Response:
        variables = body.get("variables") or {}
        repo = f"{variables.get('owner')}/{variables.get('name')}"
        if self._authorised(bearer, repo) is None:
            return httpx.Response(
                200, json={"data": None, "errors": [{"type": "NOT_FOUND"}]}
            )
        nodes = self.threads.get((repo, int(variables.get("number") or 0)), [])
        page = {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}
        return httpx.Response(
            200,
            json={"data": {"repository": {"pullRequest": {"reviewThreads": page}}}},
        )
