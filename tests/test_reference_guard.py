from __future__ import annotations

import hashlib
import re
import subprocess
from collections.abc import Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REFERENCE_DIGESTS = {
    "304e70674c6427fe873f55a86bf243faa96cd28a546ae65a176d3d36dc4c2e52",
    "32ed1e64fbc58ca5c03052f14cfa7085b2696b55f0a09cdca78289aa3cca6c8f",
    "415dfa6871c990d64701066d24b7260a6f2849e93def7fecb5d5f0d9e8c8bdcf",
    "54c5aee7536a923ba6a4530b274bfe41ed453fa6368db80fa95c38a07389d905",
    "a6368fc03511d3742b2af11f15248efaaccad8a7dea5e257f7be0756c4214a0b",
    "bc486186a1a78cdf2a7675680aaaf60b410a840c6732393fcbccd2dd5ac24907",
}
WORD_RUNS = (re.compile(r"[a-z0-9]+"), re.compile(r"[a-z0-9-]+"))
LOCK_FILES = {
    "package-lock.json",
    "pnpm-lock.yaml",
    "poetry.lock",
    "uv.lock",
    "yarn.lock",
}


def _git(*args: str) -> bytes:
    return subprocess.check_output(("git", *args), cwd=ROOT)


def _tracked_paths() -> list[Path]:
    return [Path(raw.decode()) for raw in _git("ls-files", "-z").split(b"\0") if raw]


def _is_lock_file(path: Path) -> bool:
    return path.name in LOCK_FILES or path.suffix == ".lock"


def _reference_failures(paths: Iterable[Path], *, root: Path = ROOT) -> list[str]:
    failures: list[str] = []
    for path in paths:
        if _is_lock_file(path):
            continue
        full_path = path if path.is_absolute() else root / path
        try:
            content = full_path.read_bytes()
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if b"\0" in content:
            continue
        display_path = full_path.relative_to(root)
        for line_number, line in enumerate(text.lower().splitlines(), 1):
            if any(
                hashlib.sha256(match.group().encode()).hexdigest() in REFERENCE_DIGESTS
                for pattern in WORD_RUNS
                for match in pattern.finditer(line)
            ):
                failures.append(f"{display_path}:{line_number}: listed reference")
    return failures


def test_repository_names_no_listed_reference() -> None:
    failures = _reference_failures(_tracked_paths())

    assert not failures, "\n".join(failures)


def test_guard_reports_file_and_line_without_the_word(tmp_path: Path) -> None:
    listed_reference = bytes((105, 110, 98, 111, 120, 98, 105, 116)).decode()
    sample = tmp_path / "sample.txt"
    sample.write_text(f"safe\n{listed_reference}\n")

    report = "\n".join(_reference_failures([sample], root=tmp_path))

    assert "sample.txt:2" in report
    assert listed_reference not in report


def test_guard_allows_executable_changes_and_new_modules(tmp_path: Path) -> None:
    existing = tmp_path / "existing.py"
    existing.write_text("def compute():\n    return 1\n")
    assert not _reference_failures([existing], root=tmp_path)

    existing.write_text("def compute():\n    return 2 + 3\n")
    added = tmp_path / "added.py"
    added.write_text("from existing import compute\n\nresult = compute()\n")

    assert not _reference_failures([existing, added], root=tmp_path)
