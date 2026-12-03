"""CI never pulls from Docker Hub without the mirror (#109).

Run 37989805603 on main failed before any repository code ran: the `postgres`
service and the Caddyfile check both got Docker Hub's `toomanyrequests`.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CI = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
SCRIPT = ROOT / "scripts" / "ci_docker_mirror.sh"
MIRROR_STEP = "run: bash scripts/ci_docker_mirror.sh"
DOCKER_PULLS = re.compile(
    r"docker(-compose\b| compose\b).*\b(up|pull|run|build|create)\b"
    r"|docker (image |container |buildx )?(run|build|pull|create)\b"
)


def _jobs():
    body = CI.split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([A-Za-z0-9_-]+):\n", body, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def test_the_job_parser_sees_every_job():
    assert list(_jobs()) == ["tests", "coverage", "lint", "deployment-checks", "deploy"]


def test_no_job_pulls_an_image_before_its_steps():
    # Service and job containers and docker:// actions are pulled at job
    # setup, before any step, so they bypass the mirror.
    assert "services:" not in CI
    assert not re.search(r"^\s+(image|container):", CI, flags=re.MULTILINE)
    assert "docker://" not in CI


def test_every_docker_pull_runs_after_the_mirror_step():
    for name, job in _jobs().items():
        pulls = [m.start() for m in DOCKER_PULLS.finditer(job)]
        if not pulls:
            continue
        assert MIRROR_STEP in job, name
        mirror_at = job.index(MIRROR_STEP)
        assert all(at > mirror_at for at in pulls), name


def test_the_pull_patterns_cover_each_docker_command_ci_runs():
    # The jobs that pull today; the deploy job only runs docker on the VM.
    jobs = _jobs()
    assert DOCKER_PULLS.search(jobs["tests"])
    assert DOCKER_PULLS.search(jobs["deployment-checks"])
    for command in (
        "docker pull caddy:2",
        "docker image pull caddy:2",
        "docker container run postgres:17",
        "docker buildx build .",
        "docker compose -f x.yml up -d",
        "docker compose build",
        "docker-compose up",
    ):
        assert DOCKER_PULLS.search(command), command
    # Reads that never pull stay out of the guard.
    for command in ("docker inspect postgres", "docker compose -f x.yml config -q"):
        assert not DOCKER_PULLS.search(command), command


def test_postgres_is_docker_hubs_image_like_production():
    compose = (ROOT / "deploy" / "compose.yml").read_text()
    assert "image: postgres:17" in compose
    assert re.search(
        r"^\s+postgres:17( -c \S+)*$", _jobs()["tests"], flags=re.MULTILINE
    )


def _run_script(tmp_path, existing, mirrors_reported=True, images=(), serves=None):
    if not shutil.which("jq"):
        pytest.skip("jq is not installed")
    config = tmp_path / "daemon.json"
    if existing is not None:
        config.write_text(existing)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    # sudo runs its command against the temp config; systemctl, docker and
    # sleep are recorded, and docker info reports what the config now holds.
    # `serves` maps an image reference to the call from which its pull
    # succeeds; a reference it lacks never pulls.
    (tmp_path / "serves").write_text(
        "".join(f"{ref} {first}\n" for ref, first in (serves or {}).items())
    )
    (bin_dir / "sudo").write_text(
        f"""#!/bin/bash
args=()
for a in "$@"; do args+=("${{a//\\/etc\\/docker\\/daemon.json/{config}}}"); done
"${{args[@]}}"
"""
    )
    (bin_dir / "systemctl").write_text(f'#!/bin/bash\necho "systemctl $*" >> {calls}\n')
    (bin_dir / "sleep").write_text(f'#!/bin/bash\necho "sleep $*" >> {calls}\n')
    (bin_dir / "docker").write_text(
        f"""#!/bin/bash
echo "docker $*" >> {calls}
case "$1" in
  info) {"jq -c '.[\"registry-mirrors\"]' " + str(config) if mirrors_reported else "echo []"} ;;
  pull)
    count=$(grep -cxF "docker pull $2" {calls})
    first=$(awk -v ref="$2" '$1 == ref {{print $2}}' {tmp_path / "serves"})
    [ -n "$first" ] && [ "$count" -ge "$first" ] ;;
esac
"""
    )
    for path in bin_dir.iterdir():
        path.chmod(0o755)
    result = subprocess.run(
        ["bash", str(SCRIPT), *images],
        env=dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}"),
        text=True,
        capture_output=True,
    )
    text = config.read_text() if config.exists() else ""
    return result, text, calls.read_text() if calls.exists() else ""


def test_the_script_adds_the_mirror_and_keeps_the_daemon_config(tmp_path):
    existing = '{"exec-opts": ["x"], "registry-mirrors": ["https://other"]}'
    result, config, calls = _run_script(tmp_path, existing)
    assert result.returncode == 0, result.stderr
    assert '"exec-opts"' in config
    assert re.search(r'"https://mirror.gcr.io",\s*"https://other"', config)
    assert "systemctl restart docker" in calls
    assert "docker info" in calls


def test_the_script_writes_a_config_when_there_is_none(tmp_path):
    result, config, _ = _run_script(tmp_path, None)
    assert result.returncode == 0, result.stderr
    assert "https://mirror.gcr.io" in config


def test_the_script_fails_when_the_daemon_reports_no_mirror(tmp_path):
    result, _, _ = _run_script(tmp_path, "{}", mirrors_reported=False)
    assert result.returncode != 0


def test_a_bad_daemon_config_is_left_untouched(tmp_path):
    existing = '{"exec-opts": ["x"], "registry-mirrors": "not-a-list"}'
    result, config, calls = _run_script(tmp_path, existing)
    assert result.returncode != 0
    assert config == existing
    assert "systemctl" not in calls


@pytest.mark.parametrize(
    "existing",
    [" \n\t\n", '{"a": 1} {"b": 2}', '["x"]', "1", "null", '{"a": '],
    ids=["whitespace", "two-objects", "array", "number", "null", "malformed"],
)
def test_a_daemon_config_that_is_not_one_object_is_left_untouched(tmp_path, existing):
    result, config, calls = _run_script(tmp_path, existing)
    assert result.returncode != 0
    assert config == existing
    assert "systemctl" not in calls
    assert "docker" not in calls


def test_each_job_prepulls_its_images_through_the_mirror():
    # The daemon mirror alone fell back to Docker Hub in run 37991918410.
    jobs = _jobs()
    assert "ci_docker_mirror.sh postgres:17" in jobs["tests"]
    assert "caddy:2 python:3.13-slim postgres:17" in jobs["deployment-checks"]
    assert "mirror.gcr.io/library/$image" in SCRIPT.read_text()


MIRRORED = "mirror.gcr.io/library/"


def _prepull(tmp_path, serves, images=("postgres:17", "caddy:2")):
    result, _, calls = _run_script(tmp_path, "{}", images=images, serves=serves)
    return result, [
        line
        for line in calls.splitlines()
        if not line.startswith(("systemctl", "docker info"))
    ]


def test_the_script_pulls_each_image_from_the_mirror_and_tags_it(tmp_path):
    result, calls = _prepull(
        tmp_path, {f"{MIRRORED}postgres:17": 1, f"{MIRRORED}caddy:2": 1}
    )
    assert result.returncode == 0, result.stderr
    assert calls == [
        f"docker pull {MIRRORED}postgres:17",
        f"docker tag {MIRRORED}postgres:17 postgres:17",
        f"docker pull {MIRRORED}caddy:2",
        f"docker tag {MIRRORED}caddy:2 caddy:2",
    ]


def test_the_script_falls_back_to_docker_hub_when_the_mirror_misses(tmp_path):
    result, calls = _prepull(tmp_path, {"postgres:17": 1}, images=("postgres:17",))
    assert result.returncode == 0, result.stderr
    assert calls == [f"docker pull {MIRRORED}postgres:17", "docker pull postgres:17"]


def test_the_script_retries_with_backoff_until_a_pull_succeeds(tmp_path):
    result, calls = _prepull(
        tmp_path, {f"{MIRRORED}postgres:17": 3}, images=("postgres:17",)
    )
    assert result.returncode == 0, result.stderr
    assert calls == [
        f"docker pull {MIRRORED}postgres:17",
        "docker pull postgres:17",
        "sleep 10",
        f"docker pull {MIRRORED}postgres:17",
        "docker pull postgres:17",
        "sleep 20",
        f"docker pull {MIRRORED}postgres:17",
        f"docker tag {MIRRORED}postgres:17 postgres:17",
    ]


def test_the_script_fails_when_neither_source_serves_an_image(tmp_path):
    result, calls = _prepull(tmp_path, {})
    assert result.returncode != 0
    one_attempt = [f"docker pull {MIRRORED}postgres:17", "docker pull postgres:17"]
    assert calls == [*one_attempt, "sleep 10", *one_attempt, "sleep 20", *one_attempt]
    # The job stops at the first image it cannot pull.
    assert not any("caddy" in line for line in calls)
