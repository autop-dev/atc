"""The seam: signed App webhook → job → the real runner → verdict / PR.

Everything real except GitHub and the agent CLI: the plane is this app (the
real routes, store and plane-actions outbox against PostgreSQL), GitHub is
the in-process fake, and the runner is a real `runner` checkout's own code
(the one an Autop job pins, else the sibling clone: `RUNNER_CHECKOUT`) —
`PlaneClient`, `Worker`, the lease session with its heartbeat thread, the
per-job token broker behind the `gh` shim and git credential helper, and the
`pr_review` / `implement` executors — talking HTTP to the app through the
test client's transport. The agent CLI is a script (a scripted reviewer; a
coder that commits, pushes to a local bare origin and opens a PR through the
`gh` shim), as in the runner's own executor tests.

Skipped when there is no runner checkout (CI checks out `atc` alone).
"""

from __future__ import annotations

import json
import os
import pathlib
import ssl
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from atc.api import runner_v1
from atc.protocol import PROTOCOL_MIN, negotiate
from tests.conftest import RUNNER_CHECKOUT as RUNNER
from tests.conftest import requires_db
from tests.harness import PUBLIC
from tests.world import SHA, World

if (RUNNER / "autop_runner").is_dir() and str(RUNNER) not in sys.path:
    sys.path.insert(0, str(RUNNER))


def _runner_speaks_the_plane() -> bool:
    """A checkout older than the plane's floor would only be refused (426)."""
    try:
        from autop_runner import protocol as runner_protocol
    except ImportError:
        return False
    return (
        negotiate(runner_protocol.PROTOCOL_MIN, runner_protocol.PROTOCOL_MAX)
        is not None
    )


pytestmark = [
    requires_db,
    pytest.mark.skipif(
        not (RUNNER / "autop_runner").is_dir(), reason="runner checkout not present"
    ),
    pytest.mark.skipif(
        (RUNNER / "autop_runner").is_dir() and not _runner_speaks_the_plane(),
        reason=f"runner checkout predates the plane's protocol {PROTOCOL_MIN}",
    ),
]

REPO = {"id": 8801, "full_name": "acme/app", "default_branch": "main"}

FAKE_REVIEWER = r"""#!{python}
import json, os, sys
sys.stdin.read()
def emit(evt): print(json.dumps(evt), flush=True)
emit({{"type": "system", "subtype": "init", "model": "opus", "session_id": "r-1"}})
emit({{"type": "result", "subtype": "success", "num_turns": 1,
       "result": os.environ["REVIEW_MD"]}})
"""

FAKE_GH_REVIEW = r"""#!{python}
import os, sys
args = sys.argv[1:]
if args[:2] == ["pr", "view"] and "headRefOid" in args:
    print(os.environ["HEAD_SHA"])
elif args[:2] == ["pr", "view"]:
    print("Add one\n\nCloses #3")
elif args[:2] == ["pr", "diff"]:
    sys.stdout.write("diff --git a/one.py b/one.py\n--- a/one.py\n+++ b/one.py\n+x\n")
"""

FAKE_CODER = r"""#!{python}
import json, os, pathlib, subprocess, sys
sys.stdin.read()
def emit(evt): print(json.dumps(evt), flush=True)
emit({{"type": "system", "subtype": "init", "model": "opus", "session_id": "s-1"}})
def git(*a): subprocess.run(["git", *a], check=True, capture_output=True)
pathlib.Path("feature.py").write_text("print('hi')\n")
git("add", "-A"); git("commit", "-qm", "feat: the feature")
# The job's push allowance names one fully qualified ref (runner#203): a
# bare `HEAD` is refused, as it is for a real agent.
branch = subprocess.run(["git", "symbolic-ref", "--short", "HEAD"], check=True,
                        capture_output=True, text=True).stdout.strip()
git("push", "-q", "-u", "origin", f"HEAD:refs/heads/{{branch}}")
emit({{"type": "system", "subtype": "vcs_state_changed", "kind": "push",
       "session_id": "s-1"}})
out = subprocess.run(["gh", "pr", "create", "--draft", "--label", "autop",
                      "--title", "t", "--body", "Closes #7"],
                     capture_output=True, text=True, check=True).stdout
emit({{"type": "system", "subtype": "code_change_published",
       "identifier": out.rsplit("/", 1)[-1].strip()}})
emit({{"type": "result", "subtype": "success", "result": "done", "num_turns": 1}})
"""

FAKE_GH_IMPLEMENT = r"""#!{python}
import json, os, pathlib, sys
state = pathlib.Path(os.environ["GH_STATE"])
calls = json.loads(state.read_text()) if state.exists() else {{"calls": [], "prs": {{}}}}
calls["calls"].append({{"argv": sys.argv[1:], "token": os.environ.get("GH_TOKEN", "")}})
args = sys.argv[1:]
out = ""
if args[:2] == ["pr", "create"]:
    calls["prs"]["feat/issue-7"] = 40
    out = "https://github.com/acme/app/pull/40\n"
elif args[:1] == ["api"] and args[1].endswith("/pulls"):
    head = [a for a in args if a.startswith("head=")][0].split(":", 1)[1]
    out = str(calls["prs"].get(head, "")) + "\n"
elif args[:1] == ["api"] and "/comments" in args[1]:
    out = "[[]]"
elif args[:1] == ["api"] and "/dependencies/blocked_by" in args[1]:
    out = "[[]]"
elif args[:1] == ["api"]:
    out = json.dumps({{"state": "open"}})
state.write_text(json.dumps(calls))
sys.stdout.write(out)
"""


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


@pytest.fixture(autouse=True)
def claude_json(monkeypatch, tmp_path):
    """Never touch the developer's real ~/.claude.json: the runner trusts each
    worktree there through one shared temp file, so parallel runs also collide."""
    from autop_runner.executor import runtime_prep

    path = tmp_path / "claude.json"
    monkeypatch.setattr(runtime_prep, "CLAUDE_JSON", path)
    return path


def _script(path: pathlib.Path, body: str) -> pathlib.Path:
    path.write_text(body.format(python=sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _git(cwd, *args, env=None):
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _certificate(root: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """Make a throwaway loopback CA/server certificate without logging its key."""
    certificate = root / "seam.crt"
    key = root / "seam.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-keyout",
            str(key),
            "-out",
            str(certificate),
        ],
        check=True,
        capture_output=True,
    )
    key.chmod(0o600)
    return certificate, key


def _git_backend_handler(root: pathlib.Path):
    class GitBackendHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self._serve()

        def do_POST(self) -> None:
            self._serve()

        def _serve(self) -> None:
            parsed = urlsplit(self.path)
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length else b""
            env = {
                name: os.environ[name]
                for name in ("HOME", "LANG", "LC_ALL", "PATH", "TMPDIR")
                if name in os.environ
            }
            env.update(
                {
                    "GIT_PROJECT_ROOT": str(root),
                    "GIT_HTTP_EXPORT_ALL": "1",
                    "PATH_INFO": parsed.path,
                    "QUERY_STRING": parsed.query,
                    "REQUEST_METHOD": self.command,
                    "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                    "CONTENT_LENGTH": str(length),
                    "REMOTE_ADDR": self.client_address[0],
                    "SERVER_PROTOCOL": self.protocol_version,
                }
            )
            result = subprocess.run(
                ["git", "http-backend"],
                input=body,
                env=env,
                capture_output=True,
                check=False,
            )
            headers, separator, response = result.stdout.partition(b"\r\n\r\n")
            if not separator:
                headers, separator, response = result.stdout.partition(b"\n\n")
            if result.returncode != 0 or not separator:
                self.send_error(500, "git http-backend failed")
                return
            status = 200
            response_headers = []
            for line in headers.decode("latin-1").splitlines():
                name, value = line.split(":", 1)
                if name.lower() == "status":
                    status = int(value.strip().split(" ", 1)[0])
                elif name.lower() != "content-length":
                    response_headers.append((name, value.strip()))
            self.send_response(status)
            for name, value in response_headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, _format, *_args) -> None:
            pass

    return GitBackendHandler


def _https_origin(
    root: pathlib.Path, origin: pathlib.Path, request
) -> tuple[str, dict]:
    """Serve one throwaway origin through the production HTTPS allowlist."""
    from autop_runner import gitenv

    certificate, key = _certificate(root)
    _git(origin, "config", "http.receivepack", "true")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _git_backend_handler(root))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def stop() -> None:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    request.addfinalizer(stop)
    url = (
        f"https://127.0.0.1:{server.server_port}/{origin.relative_to(root).as_posix()}"
    )
    git_env = gitenv.runner_git_env(
        {
            "PATH": os.environ["PATH"],
            "HOME": str(root),
            "GIT_SSL_CAINFO": str(certificate),
        }
    )
    for _ in range(100):
        probe = subprocess.run(
            ["git", "ls-remote", url, "refs/heads/main"],
            env=git_env,
            capture_output=True,
            text=True,
        )
        if probe.returncode == 0:
            return url, git_env
        time.sleep(0.02)
    raise RuntimeError(f"HTTPS origin did not serve the seam: {probe.stderr}")


def _runner(api, world, executors):
    from autop_runner.client import PlaneClient
    from autop_runner.worker import Worker

    transport = api.client()._transport  # the app itself, over HTTP semantics
    client = PlaneClient(PUBLIC, world.runner.token, transport=transport)
    worker = Worker(client, {}, executors=executors, sleep=lambda _: None)
    return client, worker


def _signed(api, event, payload):
    r = api.webhook(
        "atc", event, {"repository": REPO, "sender": {"login": "bob"}, **payload}
    )
    assert r.status_code == 200, r.text
    return r.json()["outcome"]


def test_the_suite_undoes_a_job_env_so_the_fixtures_push_to_their_origin(api, tmp_path):
    from autop_runner.credentials.broker import TokenBroker
    from autop_runner.credentials.env import job_env

    from tests.conftest import undone

    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(remote))
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(remote), str(clone))
    (clone / "README.md").write_text("seam\n")
    _git(clone, "add", "README.md")
    _git(
        clone,
        "-c",
        "user.name=Seam",
        "-c",
        "user.email=seam@example.test",
        "commit",
        "-qm",
        "base",
    )
    _git(clone, "branch", "-M", "main")

    client, _ = _runner(api, World(api), {})
    with TokenBroker(
        client, {"job_id": "seam-undo"}, push_refs="refs/heads/epic/x"
    ) as broker:
        env = job_env(broker, {"PATH": os.environ["PATH"], "HOME": str(tmp_path)})
        refused = subprocess.run(
            ["git", "push", "-q", str(remote), "main"],
            cwd=clone,
            env=env,
            capture_output=True,
            text=True,
        )
        assert refused.returncode != 0
        assert "autop: this job may push only to refs/heads/epic/x" in refused.stderr
        assert _git(remote, "for-each-ref") == ""

        subprocess.run(
            ["git", "push", "-q", str(remote), "main"],
            cwd=clone,
            env=undone(env),
            check=True,
        )

    assert _git(remote, "rev-parse", "main") == _git(clone, "rev-parse", "main")


def test_a_webhook_review_runs_on_the_runner_and_posts_once(api, tmp_path):
    from autop_runner.config import RunnerConfig
    from autop_runner.executor import review as rv
    from autop_runner.executor.settings import RuntimeSettings

    fake = api.fake
    fake.add_pull("acme/app", 12, sha=SHA, files=["one.py"])
    world = World(api)
    assert (
        _signed(
            api,
            "pull_request",
            {
                "action": "opened",
                "pull_request": {
                    "number": 12,
                    "state": "open",
                    "draft": False,
                    "labels": [{"name": "autop"}],
                    "head": {
                        "sha": SHA,
                        "ref": "feat/x",
                        "repo": {"full_name": "acme/app"},
                    },
                    "base": {"ref": "main"},
                },
            },
        )
        == "applied"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _script(bin_dir / "gh", FAKE_GH_REVIEW)
    reviewer = _script(tmp_path / "claude", FAKE_REVIEWER)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "HEAD_SHA": SHA,
        "REVIEW_MD": "VERDICT: REQUEST_CHANGES\n- [BLOCKING] one.py:1 — bug (spec: none)",
    }
    config = RunnerConfig.from_dict(
        {"schema_version": 1, "name": "mini", "repos": {}, "runtimes": ["claude"]}
    )
    settings = RuntimeSettings(state_dir=tmp_path / "state", claude_bin=str(reviewer))
    client, worker = _runner(
        api, world, {"pr_review": rv.make_pr_review_executor(config, settings, env)}
    )
    job = client.claim(wait_seconds=0, request_id="seam-review-0001")["job"]
    assert job["kind"] == "pr_review" and job["packet"]["pr"]["head_sha"] == SHA
    worker.execute(job)
    (review,) = fake.reviews[("acme/app", 12)]
    assert review["user"]["login"] == "autop-reviewer[bot]"
    assert review["state"] == "CHANGES_REQUESTED" and review["commit_id"] == SHA
    assert "[BLOCKING] one.py:1" in review["body"]
    assert world.state(job["job_id"])["state"] == "succeeded"


def test_a_p0_issue_becomes_a_ready_pr_with_its_card_moved(
    api, tmp_path, monkeypatch, request, claude_json
):
    from autop_runner.config import RunnerConfig
    from autop_runner.executor import publication
    from autop_runner.executor.implement import make_implement_executor
    from autop_runner.executor.settings import RuntimeSettings

    monkeypatch.setattr(publication, "PR_INDEXING_ATTEMPTS", 1)
    fake = api.fake
    fake.issues[("acme/app", 7)] = {
        "number": 7,
        "state": "open",
        "body": "Do the thing",
        "labels": [{"name": "P0"}],
    }
    fake.add_card("acme", 1, "acme/app", 7, status="Todo")
    # The PR the coder's `gh pr create` opens (number 40) as GitHub would
    # then show it to the plane.
    fake.add_pull(
        "acme/app", 40, sha=SHA, ref="feat/issue-7", draft=True, labels=("autop",)
    )
    world = World(api, runtimes=("claude",))
    assert (
        _signed(
            api, "issues", {"action": "opened", "issue": fake.issues[("acme/app", 7)]}
        )
        == "applied"
    )
    assert fake.card("acme", 1, "acme/app", 7)["status"] == "In Progress"

    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", "-q", str(origin), str(seed))
    (seed / "README.md").write_text("app\n")
    _git(seed, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    _git(seed, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")
    _git(seed, "push", "-q", "origin", "main")
    origin_url, git_env = _https_origin(tmp_path, origin, request)
    clone = tmp_path / "ws" / "app"
    clone.parent.mkdir()
    _git(clone.parent, "clone", "-q", origin_url, str(clone), env=git_env)
    _git(clone, "remote", "set-head", "origin", "main", env=git_env)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _script(bin_dir / "gh", FAKE_GH_IMPLEMENT)
    coder = _script(tmp_path / "claude", FAKE_CODER)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "GH_STATE": str(tmp_path / "gh.json"),
        "GIT_AUTHOR_NAME": "agent",
        "GIT_AUTHOR_EMAIL": "a@a",
        "GIT_COMMITTER_NAME": "agent",
        "GIT_COMMITTER_EMAIL": "a@a",
        "GIT_SSL_CAINFO": git_env["GIT_SSL_CAINFO"],
    }
    config = RunnerConfig.from_dict(
        {
            "schema_version": 1,
            "name": "mini",
            "repos": {"acme/app": {"workspace": str(clone)}},
            "runtimes": ["claude"],
        }
    )
    settings = RuntimeSettings(state_dir=tmp_path / "state", claude_bin=str(coder))
    client, worker = _runner(
        api,
        world,
        {"implement": make_implement_executor(config, settings, base_env=env)},
    )
    job = client.claim(wait_seconds=0, request_id="seam-implement-0001")["job"]
    assert job["kind"] == "implement" and job["packet"]["issue"]["number"] == 7
    worker.execute(job)
    assert world.state(job["job_id"])["state"] == "succeeded"
    assert _git(origin, "rev-parse", "feat/issue-7")  # the push reached origin
    assert str(clone) in json.loads(claude_json.read_text())["projects"]
    pull = fake.pulls[("acme/app", 40)]
    assert pull["draft"] is False
    ready = [w for w in fake.writes if w["what"] == "ready" and w["number"] == 40]
    assert ready and ready[0]["app"] == "atc"
    assert fake.card("acme", 1, "acme/app", 7)["status"] == "Ready for Review"
    # Every gh call of the job carried a per-job Coder token from the plane.
    calls = json.loads((tmp_path / "gh.json").read_text())["calls"]
    tokens = {c["token"] for c in calls}
    assert tokens and all(t.startswith("ghs_") for t in tokens)
    minted = {t: i for t, i in fake.inst_tokens.items() if t in tokens}
    coder_installation = next(
        i for i, inst in fake.installations.items() if inst.app == "coder"
    )
    assert set(minted.values()) == {coder_installation}
