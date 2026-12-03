"""SC-001: a bootstrapped control checkout can directly run spec-kit."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tarfile
from pathlib import Path

import httpx
import pytest

from atc.store import actions as outbox
from tests import fakegithub
from tests.conftest import requires_db
from tests.test_setup_actions import _confirm, _pr, _rows
from tests.test_setup_actions import setup_world as setup_world
from tests.world import CONTROL

pytestmark = requires_db
SCRIPT = ".specify/scripts/bash/create-new-feature.sh"


@pytest.fixture
def scaffold(monkeypatch):
    fixture = Path(__file__).parent / "fixtures/setup-scaffold/pinned.tar.gz"
    prefix = "templates/control-repo/"
    with tarfile.open(fixture) as archive:
        manifest = json.load(archive.extractfile(prefix + "manifest.json"))
        files, modes = {}, {}
        for path, entry in manifest["files"].items():
            if entry["mode"] != "copy":
                continue
            member = archive.getmember(prefix + path)
            data = archive.extractfile(member).read()
            assert hashlib.sha256(data).hexdigest() == entry["sha256"]
            files[path] = data.decode()
            modes[path] = "100755" if member.mode & 0o111 else "100644"
    monkeypatch.setattr(fakegithub, "SCAFFOLD_FILES", files)
    monkeypatch.setattr(fakegithub, "SCAFFOLD_MODES", modes)
    return files, modes


def _bootstrap(setup_world):
    return _confirm(
        setup_world,
        [
            {
                "index": 0,
                "kind": "control_bootstrap",
                "repo": CONTROL["full_name"],
                "files": {
                    "AGENTS.md": "# Control\n",
                    ".specify/memory/constitution.md": "# Constitution\n",
                },
                "pr": _pr("chore: bootstrap control"),
            }
        ],
    )


def _retry(world, session):
    with world.api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'pending', attempts = 1, "
            "not_before = CURRENT_TIMESTAMP WHERE workspace_id = %s AND group_key = %s",
            (world.workspace_id, f"setup:{session.id}"),
        )


def _git(checkout, *args, data=None):
    return (
        subprocess.run(
            ["git", "-C", str(checkout), *args],
            input=data,
            capture_output=True,
            check=True,
        )
        .stdout.decode()
        .strip()
    )


@pytest.mark.parametrize("ambiguous_update", [False, True])
@pytest.mark.parametrize("existing_nonexecutable", [False, True])
def test_bootstrap_checkout_directly_executes_specify_and_retries_once(
    setup_world, scaffold, tmp_path, ambiguous_update, existing_nonexecutable
):
    world, _svc, store, _project, _account = setup_world
    fake = world.api.fake
    repo = CONTROL["full_name"]
    fake.files[(repo, "main", "existing.txt")] = "keep me\n"
    if existing_nonexecutable:
        # An earlier Contents API bootstrap has identical bytes but no +x.
        for path, text in scaffold[0].items():
            fake.files[(repo, "main", path)] = text
    fake.fail_tree_ref_updates = int(ambiguous_update)
    session = _bootstrap(setup_world)
    branch = f"autop/setup-{session.id}"

    assert world.run_actions() == 1
    if ambiguous_update:
        assert store.get(session.id).state == "filing"
        assert not fake.pulls
        _retry(world, session)
        assert world.run_actions() == 1
    assert store.get(session.id).state == "filed"
    assert len(fake.git_commits) == 1
    head = fake.branch_heads[(repo, branch)]
    published = fake.git_trees[fake.git_commits[head]["tree"]]["tree"]
    by_path = {entry["path"]: entry for entry in published}
    files, modes = scaffold
    assert by_path[SCRIPT]["mode"] == "100755"
    assert all(by_path[path]["mode"] == mode for path, mode in modes.items())
    assert by_path["specs/README.md"]["mode"] == "100644"
    assert "existing.txt" in by_path
    assert {
        write["app"]
        for write in fake.writes
        if write["what"] in {"create_tree", "create_commit", "update_ref"}
    } == {"coder"}

    # Build the published index from API contents/modes, then let Git create
    # the checkout. No chmod or explicit bash masks a lost executable bit.
    _git(tmp_path, "init", "-q")
    for entry in published:
        data = fake.git_blobs[entry["sha"]]
        sha = _git(tmp_path, "hash-object", "-w", "--stdin", data=data)
        _git(
            tmp_path,
            "update-index",
            "--add",
            "--cacheinfo",
            entry["mode"],
            sha,
            entry["path"],
        )
    _git(tmp_path, "checkout-index", "--all")
    for path, text in files.items():
        assert (tmp_path / path).read_bytes() == text.encode()
    result = subprocess.run(
        [
            str(tmp_path / SCRIPT),
            "--json",
            "--short-name",
            "bootstrap-smoke",
            "Bootstrap smoke",
        ],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=30,
        check=True,
    )
    created = json.loads(result.stdout)
    assert Path(created["SPEC_FILE"]).is_file()
    assert "001-bootstrap-smoke" in created["SPEC_FILE"]

    before = (len(fake.writes), len(fake.content_writes))
    _retry(world, session)
    assert world.run_actions() == 1
    assert fake.branch_heads[(repo, branch)] == head
    assert (len(fake.writes), len(fake.content_writes)) == before
    assert len(fake.pulls) == 1


@pytest.mark.parametrize("boundary", [2, 3, 4])
def test_bootstrap_fences_each_tree_commit_and_ref_write(
    setup_world, scaffold, monkeypatch, boundary
):
    world, _svc, _store, _project, _account = setup_world
    real = outbox.claim_current
    checked = 0

    def fenced(*args, **kwargs):
        nonlocal checked
        checked += 1
        return checked != boundary and real(*args, **kwargs)

    monkeypatch.setattr(outbox, "claim_current", fenced)
    _bootstrap(setup_world)
    assert world.run_actions() == 1
    assert [write["what"] for write in world.api.fake.writes] == [
        "create_ref",
        "create_tree",
        "create_commit",
    ][: boundary - 1]
    assert not world.api.fake.pulls


def test_bootstrap_ref_update_preserves_concurrent_push(setup_world, scaffold):
    world, _svc, store, _project, _account = setup_world
    fake = world.api.fake
    session = _bootstrap(setup_world)
    key = (CONTROL["full_name"], f"autop/setup-{session.id}")
    fake.push_before_ref_update[key] = "b" * 40
    assert world.run_actions() == 1
    assert fake.branch_heads[key] == "b" * 40
    assert not fake.pulls
    assert store.get(session.id).state == "filing"


@pytest.mark.parametrize("bad_tree", ["truncated", "missing", "symlink", "non_json"])
def test_bootstrap_refuses_unknown_source_modes(
    setup_world, scaffold, monkeypatch, bad_tree
):
    world, _svc, store, _project, _account = setup_world
    fake = world.api.fake
    original = fake._git_trees

    def read(method, path, bearer, request):
        response = original(method, path, bearer, request)
        if path.endswith(f"/git/trees/{fakegithub.SCAFFOLD_REF}"):
            if bad_tree == "non_json":
                return httpx.Response(200, text="not json")
            body = response.json()
            if bad_tree == "truncated":
                body["truncated"] = True
            else:
                entry = next(e for e in body["tree"] if e["path"].endswith(SCRIPT))
                if bad_tree == "missing":
                    body["tree"].remove(entry)
                else:
                    entry["mode"] = "120000"
            return httpx.Response(200, json=body)
        return response

    monkeypatch.setattr(fake, "_git_trees", read)
    session = _bootstrap(setup_world)
    assert world.run_actions() == 1
    assert not fake.git_commits and not fake.content_writes and not fake.pulls
    assert _rows(world)[0]["state"] == "pending"
    assert store.get(session.id).state == "filing"
