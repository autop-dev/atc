"""`deploy/diag/atc-diag`: fixed read-only verbs, validated arguments (D104).

A stub `docker` records argv and stdin; nothing reaches Docker. The SQL the
script would send is also executed against the migrated test database (when
`ATC_TEST_DATABASE_URL` is set) inside a read-only transaction, so a schema
change that breaks a diagnostic query fails here, not on the VM mid-incident.
"""

import dataclasses
import json
import os
import subprocess
import uuid
from pathlib import Path

import pytest

from tests import factories as f

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "diag" / "atc-diag"
SHA = "b" * 40
JOB = "3d2bdcac-3da0-43b5-b65f-eaebb11e2502"
ATC_ID = "a" * 64
PG_ID = "c" * 64
# A compose verb that changes state must never appear in any call.
MUTATING = {"up", "down", "start", "stop", "restart", "rm", "run", "kill", "build"}


@pytest.fixture
def diag(tmp_path):
    root = tmp_path / "srv"
    release = root / "releases" / f"{SHA}-12-1"
    (release / "deploy").mkdir(parents=True)
    (release / "deploy" / "compose.yml").touch()
    (root / "current").symlink_to(release)
    (root / "shared").mkdir()
    (root / "shared" / ".env").touch()
    binaries = tmp_path / "bin"
    binaries.mkdir()
    calls = tmp_path / "calls"
    stdin_log = tmp_path / "stdin"
    docker = binaries / "docker"
    docker.write_text(
        '#!/usr/bin/env bash\necho "$ATC_TAG|$*" >> "$CALLS"\n'
        'if [[ "$*" == *" exec -T postgres "* ]]; then cat >> "$STDIN_LOG"; fi\n'
        'if [[ "$*" == *" logs "* ]]; then printf "line one\\njob %s here\\n" "$JOB"; fi\n'
        'if [[ "$*" == *" ps -q atc" ]]; then echo "${ATC_ID:0:12}"; fi\n'
        'if [[ "$*" == *" ps -q postgres" ]]; then echo "$PG_ID"; fi\n'
    )
    docker.chmod(0o755)
    free = binaries / "free"
    free.write_text('#!/usr/bin/env bash\necho "Mem: 1976 1086 452"\n')
    free.chmod(0o755)
    cgroup = tmp_path / "cgroup"

    def run(*args):
        env = {
            **os.environ,
            "PATH": f"{binaries}:{os.environ['PATH']}",
            "ATC_DEPLOY_ROOT": str(root),
            "CALLS": str(calls),
            "STDIN_LOG": str(stdin_log),
            "JOB": JOB,
            "ATC_CGROUP_ROOT": str(cgroup),
            "ATC_ID": ATC_ID,
            "PG_ID": PG_ID,
        }
        proc = subprocess.run(
            ["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True
        )
        recorded = calls.read_text().splitlines() if calls.exists() else []
        sent = stdin_log.read_text() if stdin_log.exists() else ""
        for p in (calls, stdin_log):
            p.unlink(missing_ok=True)
        return proc, recorded, sent

    run.root = root
    run.cgroup = cgroup
    return run


def _compose_prefix(root: Path) -> str:
    return (
        f"{SHA}|compose --project-name atc -f {root}/current/deploy/compose.yml "
        f"--env-file {root}/shared/.env --profile prod"
    )


def test_sha_is_the_running_release_commit_without_docker(diag):
    proc, calls, _ = diag("sha")
    assert proc.returncode == 0 and proc.stdout.strip() == SHA
    assert calls == []


def test_ps_lists_every_service_under_the_deployed_tag(diag):
    proc, calls, _ = diag("ps")
    assert proc.returncode == 0
    assert calls == [
        _compose_prefix(diag.root)
        + r" ps --all --format table {{.Service}}\t{{.State}}\t{{.Status}}\t{{.Image}}"
    ]


def test_logs_default_to_the_last_hour_of_atc_capped(diag):
    proc, calls, _ = diag("logs")
    assert proc.returncode == 0
    assert calls == [
        _compose_prefix(diag.root) + " logs --no-color --since 1h --tail 5000 atc"
    ]


def test_logs_since_days_are_passed_to_docker_as_hours(diag):
    # Docker parses Go durations, which have no day unit (`1d` was refused on
    # the VM mid-incident, 2026-12-04).
    proc, calls, _ = diag("logs", "postgres", "--since", "2d")
    assert proc.returncode == 0
    assert calls == [
        _compose_prefix(diag.root) + " logs --no-color --since 48h --tail 5000 postgres"
    ]


def _scope(diag, cid, current, swap, faults):
    scope = diag.cgroup / "system.slice" / f"docker-{cid}.scope"
    scope.mkdir(parents=True)
    for name, value in {
        "memory.current": current,
        "memory.max": 640 * 2**20,
        "memory.swap.current": swap,
        "memory.swap.max": "max",
        "memory.stat": f"anon 1\npgmajfault {faults}\npgfault 9\n",
    }.items():
        (scope / name).write_text(f"{value}\n")


def test_mem_shows_ram_swap_and_major_faults_per_service(diag):
    _scope(diag, ATC_ID, 282 * 2**20, 241 * 2**20, 70888)
    proc, calls, _ = diag("mem")
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert lines[0] == "Mem: 1976 1086 452"
    rows = {line.split()[0]: line.split()[1:] for line in lines[2:]}
    # atc's abbreviated `ps -q` id still finds its full-id cgroup scope.
    assert rows["SERVICE"] == ["RAM", "LIMIT", "SWAP", "SWAP_MAX", "MAJFAULTS"]
    assert rows["atc"] == ["282M", "640M", "241M", "max", "70888"]
    # A running container whose cgroup is unreadable answers n/a, not an error.
    assert rows["postgres"] == ["n/a"] * 5
    assert rows["caddy"] == ["down"] and rows["backup"] == ["down"]
    assert calls == [
        _compose_prefix(diag.root) + f" ps -q {svc}"
        for svc in ("atc", "postgres", "caddy", "backup")
    ]


def test_logs_grep_is_a_fixed_string_filter(diag):
    proc, calls, _ = diag("logs", "caddy", "--since", "2h", "--grep", JOB)
    assert proc.returncode == 0
    assert proc.stdout == f"job {JOB} here\n"
    assert calls == [_compose_prefix(diag.root) + " logs --no-color --since 2h caddy"]


@pytest.mark.parametrize(
    "args",
    [
        ("frobnicate",),
        ("sql", "SELECT 1"),
        ("logs", "atc; rm -rf /"),
        ("logs", "web"),
        ("logs", "--since", "1h; id"),
        ("logs", "--since", "yesterday"),
        ("logs", "--grep", "a b"),
        ("logs", "--grep", "$(id)"),
        ("logs", "--follow"),
        ("job",),
        ("job", "not-a-uuid"),
        ("job", JOB + "' OR '1'='1"),
        ("job", JOB, JOB),
        ("jobs", "--state", "queued' OR 1=1 --"),
        ("jobs", "--kind", "Implement"),
        ("jobs", "--limit", "0"),
        ("jobs", "--limit", "201"),
        ("jobs", "--limit", "5;"),
        ("queue", "extra"),
        ("runners", "extra"),
        ("pulls", "--repo", "atc"),
        ("pulls", "--repo", "a/b' OR '1'='1"),
        ("pulls", "--limit", "500"),
        ("pulls", "extra"),
        ("ps", "--all"),
        ("mem", "atc"),
        ("logs", "--since", "99999d"),
        ("sha", "x"),
    ],
)
def test_anything_outside_the_fixed_shapes_is_refused_before_docker(diag, args):
    proc, calls, _ = diag(*args)
    assert proc.returncode == 2
    assert proc.stderr.startswith("atc-diag:")
    assert calls == []


def test_no_arguments_prints_usage(diag):
    proc, calls, _ = diag()
    assert proc.returncode == 2
    assert "atc-diag job UUID" in proc.stderr
    assert calls == []


@pytest.mark.parametrize(
    "args",
    [
        ("job", JOB),
        ("queue",),
        ("jobs",),
        ("jobs", "--state", "queued", "--kind", "reap_worktrees", "--limit", "5"),
        ("runners",),
        ("pulls",),
    ],
)
def test_sql_verbs_send_one_read_only_transaction_to_postgres(diag, args):
    proc, calls, sent = diag(*args)
    assert proc.returncode == 0, proc.stderr
    assert len(calls) == 1
    assert calls[0].startswith(
        _compose_prefix(diag.root) + " exec -T postgres sh -c psql"
    )
    assert sent.startswith("BEGIN READ ONLY;\n") and sent.endswith("\nROLLBACK;\n")
    lowered = sent.lower()
    for table in ("sessions", "runner_credentials", "enrollment", "webhook_deliveries"):
        assert table not in lowered


def test_no_verb_ever_issues_a_mutating_compose_command(diag):
    seen = []
    for args in (
        ("sha",),
        ("ps",),
        ("logs",),
        ("mem",),
        ("job", JOB),
        ("queue",),
        ("jobs",),
        ("runners",),
        ("pulls",),
    ):
        _, calls, _ = diag(*args)
        seen.extend(calls)
    for call in seen:
        words = call.split("|", 1)[1].split()
        verb = words[words.index("prod") + 1]
        assert verb not in MUTATING, call


def _query(sent: str) -> str:
    return sent.removeprefix("BEGIN READ ONLY;\n").removesuffix("\nROLLBACK;\n")


@pytest.mark.parametrize(
    "args",
    [
        ("job", JOB),
        ("queue",),
        ("jobs",),
        ("jobs", "--state", "succeeded", "--kind", "noop", "--limit", "3"),
        ("runners",),
        ("pulls",),
        ("pulls", "--repo", "acme/app", "--limit", "5"),
    ],
)
def test_every_query_runs_against_the_current_schema(diag, db, args):
    _, _, sent = diag(*args)
    with db.transaction() as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        row = conn.execute(_query(sent)).fetchone()
    assert row is not None


def _run(db, sent: str) -> dict:
    with db.transaction() as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        row = conn.execute(_query(sent)).fetchone()
    return json.loads(next(iter(row.values())))


def test_the_job_query_shows_job_lease_attempts_and_ordered_events(diag, db):
    _, project, store = f.workspace_with_project(db, "diag", 7)
    job = store.create_job(f.job(project.id, key="diag"))
    claim = store.claim_job(job.id, runner_id="runner-a", lease_seconds=60)
    store.append_event(claim.attempt_id, sequence=1, kind="progress", detail={"m": 1})
    store.append_event(claim.attempt_id, sequence=2, kind="summary", detail={"m": 2})

    _, _, sent = diag("job", job.id)
    doc = _run(db, sent)

    assert doc["job"]["id"] == job.id and doc["job"]["state"] == "leased"
    assert doc["lease"]["runner_id"] == "runner-a"
    assert [a["id"] for a in doc["attempts"]] == [claim.attempt_id]
    assert "claim_request_id" not in doc["attempts"][0]
    assert [e["seq"] for e in doc["events"]] == [0, 1, 2]


def test_an_unknown_job_is_a_well_formed_empty_answer(diag, db):
    _, _, sent = diag("job", str(uuid.uuid4()))
    assert _run(db, sent) == {"job": None, "lease": None, "attempts": [], "events": []}


def test_the_queue_shows_a_bound_runner(diag, db):
    _, project, store = f.workspace_with_project(db, "diagq", 8)
    job = store.create_job(
        dataclasses.replace(
            f.job(project.id, key="bound"),
            packet={"runner_id": "r-1", "min_protocol": 5},
        )
    )
    _, _, sent = diag("queue")
    queued = {q["id"]: q for q in _run(db, sent)}
    assert queued[job.id]["bound_runner"] == "r-1"
    assert queued[job.id]["min_protocol"] == "5"


def test_pulls_shows_the_merge_decision_and_reasons(diag, db):
    workspace_id, project, _ = f.workspace_with_project(db, "diag-pulls", 8)
    repo_id = project.repo_ids[0]
    with db.transaction() as conn:
        name = conn.execute(
            "SELECT full_name FROM github_repos WHERE id = %s", (repo_id,)
        ).fetchone()["full_name"]
        conn.execute(
            "INSERT INTO pr_snapshots (workspace_id, repo_id, pr_number, payload) "
            "VALUES (%s, %s, 185, %s::jsonb)",
            (
                workspace_id,
                repo_id,
                json.dumps(
                    {
                        "title": "t",
                        "head": "e" * 40,
                        "base": "epic/042-x",
                        "decision": "wait",
                        "reasons": ["checks-pending:Autop / review"],
                    }
                ),
            ),
        )

    _, _, sent = diag("pulls", "--repo", name)
    rows = _run(db, sent)

    assert [(r["repo"], r["pr"], r["decision"], r["reasons"]) for r in rows] == [
        (name, 185, "wait", ["checks-pending:Autop / review"])
    ]
