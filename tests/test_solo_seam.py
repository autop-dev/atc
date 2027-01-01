"""Solo setup and task approval across the real plane and runner."""

from __future__ import annotations

import importlib
import json
import os
import shlex
import socket
import sys
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path

import httpx
import pytest
import uvicorn

from atc import actions
from atc.app import create_app
from atc.github import pulls
from atc.protocol import SOLO_RUNNER
from atc.services import Services
from atc.solo import bootstrap, events, setup
from atc.store import JobStore
from tests.conftest import RUNNER_CHECKOUT, requires_db
from tests.solo_world import CONTROL, GIT_IDENTITY, REPO, SPEC, _git

RUNNER_SETTINGS = None
if (RUNNER_CHECKOUT / "autop_runner").is_dir():
    if str(RUNNER_CHECKOUT) not in sys.path:
        sys.path.insert(0, str(RUNNER_CHECKOUT))
    RUNNER_SETTINGS = importlib.import_module("autop_runner.executor.settings")

pytestmark = [
    pytest.mark.skipif(
        not hasattr(getattr(RUNNER_SETTINGS, "RuntimeSettings", None), "profile"),
        reason="no runner checkout with Solo profile support",
    ),
    requires_db,
]

FINDING = "- [BLOCKING] greeting.txt:1 — name the operator in the greeting (spec: US1)"
TITLE = "Greet the operator"
CHANGE_TITLE = "Add the operator greeting"
DESCRIPTION = "Add the greeting shown to the operator."
ORIGINAL = "Hello"
REVISED = "Hello, operator"

AGENT = r"""#!{python}
import json
import os
import pathlib
import subprocess
import sys

if sys.argv[1:] == ["--version"]:
    print("2.1.0 (Claude Code)")
    sys.exit()

prompt = sys.stdin.read()
root = pathlib.Path(os.environ["SEAM_ROOT"])
stage = (root / "stage").read_text()
session = "solo-" + stage
print(json.dumps({{"type": "system", "subtype": "init", "model": "opus",
                  "session_id": session}}), flush=True)

def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()

result = "VERDICT: APPROVE"
greeting = pathlib.Path("greeting.txt")
if stage in ("implement", "revise"):
    if stage == "implement":
        assert {title!r} in prompt, prompt
        greeting.write_text({original!r} + "\n")
        scratch = pathlib.Path(".autop")
        scratch.mkdir(exist_ok=True)
        (scratch / "pr.md").write_text({description!r} + "\n\nCloses #"
                                       + (root / "task-number").read_text() + "\n")
    else:
        assert {finding!r} in prompt, prompt
        assert greeting.read_text().strip() == {original!r}
        greeting.write_text({revised!r} + "\n")
    git("add", "greeting.txt")
    git("commit", "-qm", stage)
    branch = git("symbolic-ref", "HEAD")
    git("push", "-q", "origin", f"HEAD:{{branch}}")
    result = "Pushed the greeting"
elif stage in ("pre-review", "review", "re-review"):
    expected = {revised!r} if stage == "re-review" else {original!r}
    assert greeting.read_text().strip() == expected
    if stage == "review":
        result = "VERDICT: REQUEST_CHANGES\n" + {finding!r}
    elif stage == "pre-review" and "--resume" not in sys.argv:
        result = "No blocking findings in the built-in review."
else:
    raise AssertionError(stage)

with (root / "agent-calls").open("a") as calls:
    print(stage, file=calls)
print(json.dumps({{"type": "result", "subtype": "success", "result": result,
                  "num_turns": 1}}), flush=True)
"""


@dataclass(frozen=True)
class SoloPlane:
    services: Services
    url: str
    enrollment: str = field(repr=False)
    origins: dict[str, Path]
    wait_for_idle: Callable[[], None]


@contextmanager
def _serve(app, listener):
    """Run the HTTP routes while the test drives the plane's timers."""
    idle = threading.Condition()
    in_flight = 0

    async def track_requests(scope, receive, send):
        nonlocal in_flight
        with idle:
            in_flight += 1
        try:
            await app(scope, receive, send)
        finally:
            with idle:
                in_flight -= 1
                idle.notify_all()

    def wait_for_idle():
        # A response can arrive before its FastAPI background tasks finish.
        with idle:
            assert idle.wait_for(lambda: in_flight == 0, timeout=15)

    server = uvicorn.Server(
        uvicorn.Config(
            track_requests,
            lifespan="off",
            log_config=None,
            access_log=False,
            timeout_graceful_shutdown=15,
            ws="none",
        )
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while thread.is_alive() and not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started, "Solo plane did not start"
        yield wait_for_idle
    finally:
        server.should_exit = True
        thread.join(timeout=20)
        assert not thread.is_alive(), "Solo plane did not stop"


@pytest.fixture
def plane(db, migrated_url, monkeypatch, tmp_path, capsys):
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    spec = seed / "specs" / "greeting" / "spec.md"
    spec.parent.mkdir(parents=True)
    spec.write_text(SPEC)
    _git(seed, "add", "specs")
    _git(seed, "commit", "-qm", "Pin the greeting specification")
    origins = {
        repo: tmp_path.resolve() / f"{repo.split('/')[1]}.git"
        for repo in (CONTROL, REPO)
    }
    for origin in origins.values():
        _git(tmp_path, "clone", "-q", "--bare", str(seed), str(origin))

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        monkeypatch.setenv("ATC_PUBLIC_URL", url)
        monkeypatch.setenv("ATC_DATABASE_URL", migrated_url)
        monkeypatch.setenv("ATC_PROFILE", "solo")
        assert (
            setup.main(
                [
                    "init",
                    "--project",
                    "Greeting",
                    "--control",
                    str(origins[CONTROL]),
                    "--repo",
                    f"product={origins[REPO]}",
                    "--git-name",
                    GIT_IDENTITY["name"],
                    "--git-email",
                    GIT_IDENTITY["email"],
                    "--runner",
                    "seam",
                    "--pre-review",
                    "claude:sonnet",
                    "--review",
                    "claude",
                ]
            )
            == 0
        )
        enrollment = capsys.readouterr().out.strip()

        app = create_app(db=db)
        with (
            closing(app.state.services.releases),
            _serve(app, listener) as wait_for_idle,
        ):
            yield SoloPlane(app.state.services, url, enrollment, origins, wait_for_idle)


@pytest.fixture
def runner(plane, monkeypatch, tmp_path):
    from autop_runner import cli, gitenv
    from autop_runner.client import PlaneClient
    from autop_runner.config import RunnerConfig
    from autop_runner.credentials import gh_refuse
    from autop_runner.executor import runtime_prep
    from autop_runner.executor.registry import build_executors
    from autop_runner.executor.settings import RuntimeSettings
    from autop_runner.worker import Worker

    config = RunnerConfig.from_dict(
        {
            "schema_version": 1,
            "name": "seam",
            "repos_dir": str(tmp_path / "repos"),
            "repos": {},
            "runtimes": ["claude"],
        }
    )
    agent = tmp_path / "claude"
    agent.write_text(
        AGENT.format(
            python=sys.executable,
            title=TITLE,
            description=f"{CHANGE_TITLE}\n\n{DESCRIPTION}",
            finding=FINDING,
            original=ORIGINAL,
            revised=REVISED,
        )
    )
    agent.chmod(0o700)
    # Count both a PATH lookup that escapes the job environment and a call
    # that reaches the runner's own refusing shim.
    record_gh = f"echo gh >> {shlex.quote(str(tmp_path / 'gh-calls'))}\n"
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\n" + record_gh + "exit 1\n")
    gh.chmod(0o700)
    shebang, script = gh_refuse.SCRIPT.split("\n", 1)
    monkeypatch.setattr(gh_refuse, "SCRIPT", shebang + "\n" + record_gh + script)

    env = {
        "HOME": str(tmp_path),
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "PYTHONDONTWRITEBYTECODE": "1",
        "SEAM_ROOT": str(tmp_path),
        "AUTOP_PROFILE": "solo",
        "AUTOP_STATE": str(tmp_path / "state"),
        "AUTOP_CLAUDE_BIN": str(agent),
        "AUTOP_JOB_TIMEOUT": "30",
    }
    settings = RuntimeSettings.from_env(env)
    monkeypatch.setenv("PATH", env["PATH"])
    monkeypatch.setenv("HOME", env["HOME"])
    monkeypatch.setattr(runtime_prep, "CLAUDE_JSON", tmp_path / "claude.json")
    monkeypatch.setattr(gitenv, "RUNNER_PROFILE", settings.profile)

    def retry(_delay):
        pytest.fail("the worker retried an unavailable test plane")

    with closing(
        PlaneClient(
            plane.url,
            plane.enrollment,
            transport=httpx.HTTPTransport(trust_env=False),
            timeout=10,
            read=15,
            profile=settings.profile,
        )
    ) as client:
        worker = Worker(
            client,
            lambda: cli.report(config),
            executors=build_executors(config, settings, env),
            sleep=retry,
        )
        registration = worker.register()
        plane.wait_for_idle()
        assert registration["enrolled"]
        assert registration["profile"] == "solo"
        assert registration["protocol"] >= SOLO_RUNNER
        assert registration["capabilities"]["repos"] == []
        try:
            yield worker, config
        finally:
            plane.wait_for_idle()
            assert plane.services.github.refused == []
            assert not (tmp_path / "gh-calls").exists()


def _execute(plane, worker, kind):
    job = worker.client.claim(wait_seconds=0, request_id=uuid.uuid4().hex)["job"]
    assert job is not None, f"no {kind} job offered"
    assert job["kind"] == kind, job
    state = worker.execute(job)
    plane.wait_for_idle()
    saved = JobStore(plane.services.database(), bootstrap.WORKSPACE_ID).get_job(
        job["job_id"]
    )
    assert state == "succeeded", (kind, state, saved.note)
    return job


@pytest.fixture
def prepared(plane, runner):
    worker, config = runner
    pending = set(plane.origins)
    for _ in plane.origins:
        job = _execute(plane, worker, "prepare_repo")
        name = job["repo"]["full_name"]
        pending.remove(name)
        assert job["repo"]["git_dir"] == str(plane.origins[name])

    registration = worker.register()
    plane.wait_for_idle()
    assert set(registration["capabilities"]["repos"]) == plane.origins.keys()
    return worker, config


def test_runner_prepares_its_clone_from_the_local_directory(plane, prepared):
    _, config = prepared
    for name, origin in plane.origins.items():
        clone = config.clone_of(name)
        assert clone is not None, name
        assert _git(clone, "remote", "get-url", "origin") == str(origin)
        assert _git(clone, "config", "--local", "autop.repo") == name
        assert _git(clone, "rev-parse", "HEAD") == _git(origin, "rev-parse", "main")


def _settle(svc):
    for _ in range(20):
        ran = actions.run_due(svc)
        delivered = events.drain(svc)
        if not (ran or delivered):
            return
    pytest.fail("Solo actions and events did not settle")


def test_task_reaches_an_approved_sha_with_the_real_runner(
    plane, prepared, tmp_path, capsys
):
    svc = plane.services
    worker, _ = prepared
    origin = plane.origins[REPO]
    spec_sha = _git(plane.origins[CONTROL], "rev-parse", "main")
    body = tmp_path / "body.md"
    body.write_text(f"Spec: {CONTROL}@{spec_sha}:specs/greeting/spec.md#user-story-1\n")
    task_args = ["--project", "greeting", "--repo", "product"]
    assert (
        setup.main(["task", *task_args, "--title", TITLE, "--body-file", str(body)])
        == 0
    )
    number = capsys.readouterr().out.strip()
    (tmp_path / "task-number").write_text(number)
    _settle(svc)

    def state():
        assert setup.main(["state", *task_args, "--number", number]) == 0
        return json.loads(capsys.readouterr().out)

    def run(kind, stage):
        with capsys.disabled():
            print(f"\nSolo seam executing {stage}", flush=True)
        (tmp_path / "stage").write_text(stage)
        job = _execute(plane, worker, kind)
        assert job["repo"]["full_name"] == REPO
        _settle(svc)
        return job

    implement = run("implement", "implement")
    branch = implement["packet"]["branch"]
    draft = state()["change"]
    assert draft["draft"] and draft["branch"] == branch
    original_head = _git(origin, "rev-parse", f"refs/heads/{branch}")
    assert draft["head_sha"] == original_head
    pull = pulls.pull(svc.github, svc.apps["atc"].token, REPO, draft["number"])
    assert pull["title"] == CHANGE_TITLE
    assert pull["body"].startswith(DESCRIPTION)

    run("pre_review", "pre-review")
    assert state()["change"]["draft"] is False
    run("pr_review", "review")
    reviewed = state()
    assert reviewed["approved_sha"] is None
    assert [(r["state"], r["commit_id"]) for r in reviewed["reviews"]] == [
        ("CHANGES_REQUESTED", original_head),
    ]

    run("address_review", "revise")
    run("pr_review", "re-review")
    final = state()
    branch_head = _git(origin, "rev-parse", f"refs/heads/{branch}")
    assert final["change"]["number"] == draft["number"]
    assert final["approved_sha"] == final["change"]["head_sha"] == branch_head
    assert branch_head != original_head
    assert [(r["state"], r["commit_id"]) for r in final["reviews"]] == [
        ("CHANGES_REQUESTED", original_head),
        ("APPROVED", branch_head),
    ]
    calls = (tmp_path / "agent-calls").read_text().splitlines()
    assert [stage for stage, _ in groupby(calls)] == [
        "implement",
        "pre-review",
        "review",
        "revise",
        "re-review",
    ]

    commits = _git(origin, "rev-list", f"main..{branch_head}").splitlines()
    assert commits == [branch_head, original_head]
    identity = GIT_IDENTITY["name"], GIT_IDENTITY["email"]
    for commit in commits:
        author, email, committer, commit_email, message = _git(
            origin, "show", "-s", "--format=%an%n%ae%n%cn%n%ce%n%B", commit
        ).split("\n", 4)
        assert (author, email) == (committer, commit_email) == identity
        assert "co-authored-by:" not in message.lower()
