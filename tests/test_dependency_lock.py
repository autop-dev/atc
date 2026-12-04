import re
from pathlib import Path

import pytest
from packaging.requirements import Requirement

ROOT = Path(__file__).parents[1]
REGENERATION_COMMAND = (
    "pip-compile --generate-hashes --allow-unsafe "
    "--output-file requirements.lock requirements.txt"
)
LOCKED_PATTERN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[([^]]+)\])?==([^ \\]+)")
HASH_PATTERN = re.compile(r"--hash=sha256:[0-9a-f]{64}(?:\s|$)")


def _normalise_requirement(name: str, extras: str | None) -> str:
    normalised_name = re.sub(r"[-_.]+", "-", name).lower()
    if extras is None:
        return normalised_name
    normalised_extras = sorted(
        re.sub(r"[-_.]+", "-", extra.strip()).lower() for extra in extras.split(",")
    )
    return f"{normalised_name}[{','.join(normalised_extras)}]"


def _direct_requirements(path: Path) -> dict[str, Requirement]:
    requirements = {}
    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", "-")):
            continue
        requirement = Requirement(line)
        extras = ",".join(requirement.extras) or None
        key = _normalise_requirement(requirement.name, extras)
        requirements[key] = requirement
    return requirements


def _lock_entries(path: Path) -> dict[str, str]:
    entries: dict[str, str] = {}
    current = ""
    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if not current and line.startswith("--"):
            continue
        current = f"{current} {line}".strip()
        if current.endswith("\\"):
            current = current[:-1].rstrip()
            continue
        match = LOCKED_PATTERN.match(current)
        assert match, f"lock entry is not pinned with ==: {current}"
        assert HASH_PATTERN.search(current), f"lock entry has no sha256 hash: {current}"
        entries[_normalise_requirement(match.group(1), match.group(2))] = match.group(3)
        current = ""
    assert not current, f"unterminated lock entry: {current}"
    return entries


def _assert_lock_matches_requirements(requirements: Path, lock: Path) -> None:
    direct = _direct_requirements(requirements)
    locked = _lock_entries(lock)
    missing = sorted(direct.keys() - locked.keys())
    assert not missing, (
        f"requirements.lock is missing {', '.join(missing)}; regenerate it with: "
        f"{REGENERATION_COMMAND}"
    )
    incompatible = [
        f"{name}=={locked[name]} does not satisfy {requirement.specifier}"
        for name, requirement in direct.items()
        if locked[name] not in requirement.specifier
    ]
    assert not incompatible, (
        f"requirements.lock has incompatible pins: {', '.join(incompatible)}; "
        f"regenerate it with: {REGENERATION_COMMAND}"
    )


def test_lock_pins_every_direct_requirement_with_hashes() -> None:
    _assert_lock_matches_requirements(
        ROOT / "requirements.txt", ROOT / "requirements.lock"
    )


def test_dockerfile_pins_digest_and_requires_hashes() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    from_lines = [line for line in dockerfile.splitlines() if line.startswith("FROM ")]
    pinned_from = re.compile(
        r"^FROM(?:\s+--platform=\S+)?\s+\S+@sha256:[0-9a-f]{64}"
        r"(?:\s+AS\s+\S+)?$",
        re.IGNORECASE,
    )

    assert from_lines
    assert all(pinned_from.fullmatch(line) for line in from_lines)
    assert "COPY requirements.lock ./" in dockerfile
    assert "pip install --require-hashes --no-deps -r requirements.lock" in dockerfile


def test_ci_installs_runtime_from_lock() -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    install_lines = [
        line.strip()
        for line in workflow.splitlines()
        if "pip install" in line and "requirements" in line
    ]
    runtime_installs = [line for line in install_lines if "requirements.lock" in line]

    assert all("requirements.txt" not in line for line in install_lines)
    assert len(runtime_installs) == 2
    assert all("--require-hashes" in line for line in runtime_installs)


def test_unlocked_requirement_fails_with_regeneration_hint(tmp_path: Path) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("fastapi>=0.115\nmissing_package[extra]>=1\n")
    lock = tmp_path / "requirements.lock"
    lock.write_text("fastapi==1.0 \\\n    --hash=sha256:" + "a" * 64 + "\n")

    with pytest.raises(AssertionError) as error:
        _assert_lock_matches_requirements(requirements, lock)

    message = str(error.value)
    assert "missing-package" in message
    assert REGENERATION_COMMAND in message


def test_incompatible_locked_version_fails_with_regeneration_hint(
    tmp_path: Path,
) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("fastapi>=0.166\n")
    lock = tmp_path / "requirements.lock"
    lock.write_text("fastapi==0.165.1 \\\n    --hash=sha256:" + "a" * 64 + "\n")

    with pytest.raises(AssertionError) as error:
        _assert_lock_matches_requirements(requirements, lock)

    message = str(error.value)
    assert "fastapi==0.165.1 does not satisfy >=0.166" in message
    assert REGENERATION_COMMAND in message
