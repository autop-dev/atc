"""Public repository files follow the pinned open-source copy contract."""

from __future__ import annotations

import hashlib
import pathlib
import re
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
APACHE_LICENSE_SHA256 = (
    "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"
)
README_OPENING = (
    "# atc\n\n"
    "The Autop control plane: turns issues on a GitHub Projects board into leased "
    "jobs for runners, posts review verdicts and merges. FastAPI and PostgreSQL.\n\n"
    "Part of [Autop](https://github.com/autop-dev/autop), the Development "
    "Autopilot.\n"
    "**New here? Start at the [main repository]"
    "(https://github.com/autop-dev/autop)** for\n"
    "what Autop does, the architecture and how to get a first run.\n"
)
SECURITY_TEMPLATE = """# Security policy

Please report a suspected vulnerability privately:
https://github.com/autop-dev/atc/security/advisories/new

Do not open a public issue, discussion or pull request for it.

Include what you can: the component and version or commit, what you did, what
happened, and what you expected. Do not include real tokens, keys or
enrolment values; describe where they appeared instead.

Autop is maintained by one person alongside their own projects. You will get
an acknowledgement, and a fix or an explanation as soon as it is practical.

Reports about the product as a whole are welcome in any Autop repository.
"""
CONTRIBUTING_TEMPLATE = """# Contributing

Feedback is the most useful contribution, and you do not need to write code.

- A step in the setup confused you, a workflow is missing, or you want Autop to
  do something new: [tell us here](https://github.com/autop-dev/autop/issues/new/choose).
  Say what you were trying to get done and how you handle it today.
- A security problem: see [SECURITY.md](SECURITY.md).

Autop is maintained by one person alongside their own projects, so replies can
take a while.

## Code changes

Open an issue first for anything larger than a small fix, so the approach can be
agreed before you spend time on it. Working rules and the checks a change must
pass are in [AGENTS.md](AGENTS.md). Contributions are accepted under the
Apache-2.0 licence of this repository.
"""
HEADER_RE = re.compile(
    r"(?im)^[^\n]*(?:copy"
    r"right|spdx-"
    r"license-identifier|"
    r"(?:licen[cs]e(?:d)?|distributed|released)\s+under|"
    r"licen[cs]e\s*:\s*\S|"
    r"\b[A-Za-z0-9.+-]+\s+licen[cs]e\s*(?:-->|[*/#'\"]*)\s*$)[^\n]*$"
)


def _tracked_source_files() -> list[pathlib.Path]:
    completed = subprocess.run(
        ["git", "ls-files", "-z", "--", "atc", "tests", "scripts"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    paths = completed.stdout.decode().split("\0")
    return [ROOT / path for path in paths if path]


def _opening_comment_header(contents: str) -> str:
    lines = contents.splitlines(True)
    header = []
    block_comment_end = None
    docstring_delimiter = None
    for line in lines:
        stripped = line.lstrip()
        if docstring_delimiter:
            header.append(line)
            if docstring_delimiter in stripped:
                docstring_delimiter = None
        elif block_comment_end:
            header.append(line)
            if block_comment_end in stripped:
                block_comment_end = None
        elif (
            not stripped.strip()
            or stripped.startswith(("#", "//", "--"))
            or (stripped.startswith("<?xml") and stripped.rstrip().endswith("?>"))
        ):
            header.append(line)
        elif stripped.startswith("/*"):
            header.append(line)
            if "*/" not in stripped:
                block_comment_end = "*/"
        elif stripped.startswith("<!--"):
            header.append(line)
            if "-->" not in stripped:
                block_comment_end = "-->"
        elif stripped.startswith(('"""', "'''")):
            header.append(line)
            delimiter = stripped[:3]
            if stripped.count(delimiter) < 2:
                docstring_delimiter = delimiter
        else:
            break
    return "".join(header)


def _notice_lists_path(notice: str, display: str) -> bool:
    path_character = r"\w./-"
    return bool(
        re.search(
            rf"(?<![{path_character}]){re.escape(display)}(?![{path_character}])",
            notice,
        )
    )


def _unlisted_header_paths(paths: list[pathlib.Path]) -> list[str]:
    notice = (ROOT / "NOTICE").read_text(encoding="utf-8")
    unlisted = []
    for path in paths:
        try:
            header = _opening_comment_header(path.read_text(encoding="utf-8"))
        except UnicodeDecodeError:
            continue
        if not HEADER_RE.search(header):
            continue
        try:
            display = path.relative_to(ROOT).as_posix()
        except ValueError:
            display = str(path)
        if not _notice_lists_path(notice, display):
            unlisted.append(display)
    return unlisted


def _assert_no_unlisted_headers(paths: list[pathlib.Path]) -> None:
    unlisted = _unlisted_header_paths(paths)
    assert not unlisted, "unlisted third-party header: " + ", ".join(unlisted)


def test_license_is_unmodified_apache():
    contents = (ROOT / "LICENSE").read_bytes()
    assert hashlib.sha256(contents).hexdigest() == APACHE_LICENSE_SHA256


def test_notice_names_holder_and_derivation():
    assert (ROOT / "NOTICE").read_text(encoding="utf-8") == (
        "Autop control plane (ATC)\n"
        "Copyright 2026 The Autop Authors\n\n"
        "Parts of this software are derived from the Autopilot project by the same "
        "authors.\n"
    )


def test_readme_opens_with_description_and_links():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert readme.startswith(README_OPENING)
    assert "https://github.com/autop-dev/autop/issues/new/choose" in readme
    assert "[SECURITY.md](SECURITY.md)" in readme
    assert "[Apache-2.0](LICENSE)" in readme


def test_readme_has_no_local_path_or_phase_status():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "~/Projects" not in readme
    assert "/Users/" not in readme
    assert not re.search(r"autopilot-[0-9a-f]{5}", readme, re.IGNORECASE)
    assert not re.search(r"(?im)^status:\s*phase\b", readme)


def test_policy_files_follow_templates():
    assert (ROOT / "SECURITY.md").read_text(encoding="utf-8") == SECURITY_TEMPLATE
    assert (ROOT / "CONTRIBUTING.md").read_text(
        encoding="utf-8"
    ) == CONTRIBUTING_TEMPLATE


@pytest.mark.parametrize(
    ("name", "header"),
    [
        (
            "vendor.py",
            "# Copyright 2024 Example Vendor\n# SPDX-License-Identifier: MIT\n",
        ),
        ("vendor.yaml", "# Licensed under the MIT License\n"),
        ("vendor-license-label.py", "# License: MIT\n"),
        ("vendor-license-title.py", "# MIT License\n"),
        ("vendor", "# Licensed under the MIT License\n"),
    ],
)
def test_no_unlisted_third_party_header(tmp_path, name, header):
    _assert_no_unlisted_headers(_tracked_source_files())

    unlisted = tmp_path / name
    unlisted.write_text(header, encoding="utf-8")
    with pytest.raises(AssertionError, match=re.escape(name)):
        _assert_no_unlisted_headers([unlisted])


def test_header_after_thirty_opening_comment_lines_is_reported(tmp_path):
    unlisted = tmp_path / "long-header.py"
    unlisted.write_text(
        "# Header detail\n" * 30 + "# Copyright 2024 Example Vendor\n",
        encoding="utf-8",
    )

    with pytest.raises(AssertionError, match=r"long-header\.py"):
        _assert_no_unlisted_headers([unlisted])


def test_python_docstring_header_is_reported(tmp_path):
    unlisted = tmp_path / "docstring-header.py"
    unlisted.write_text(
        '"""Copyright 2024 Example Vendor. All rights reserved."""\n',
        encoding="utf-8",
    )

    with pytest.raises(AssertionError, match=r"docstring-header\.py"):
        _assert_no_unlisted_headers([unlisted])


def test_tracked_uncommon_extension_is_discovered_and_reported(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    (repo / "NOTICE").write_text(
        "Test project\nscripts/listed.c\nscripts/vendor.cpp\n", encoding="utf-8"
    )
    listed = scripts / "listed.c"
    listed.write_text("// SPDX-License-Identifier: MIT\n", encoding="utf-8")
    collision = scripts / "vendor.c"
    collision.write_text("// SPDX-License-Identifier: MIT\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "add", "NOTICE", "scripts/listed.c", "scripts/vendor.c"],
        cwd=repo,
        check=True,
    )
    monkeypatch.setattr(sys.modules[__name__], "ROOT", repo)

    tracked = _tracked_source_files()

    assert listed in tracked
    assert collision in tracked
    assert _unlisted_header_paths(tracked) == ["scripts/vendor.c"]
    with pytest.raises(AssertionError, match=r"scripts/vendor\.c"):
        _assert_no_unlisted_headers(tracked)


def test_tracked_xml_comment_after_declaration_is_reported(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    (repo / "NOTICE").write_text("Test project\n", encoding="utf-8")
    vendor = scripts / "vendor.svg"
    vendor.write_text(
        '<?xml version="1.0"?>\n<!-- Copyright 2024 Example Vendor -->\n<svg></svg>\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "NOTICE", "scripts/vendor.svg"], cwd=repo, check=True)
    monkeypatch.setattr(sys.modules[__name__], "ROOT", repo)

    with pytest.raises(AssertionError, match=r"scripts/vendor\.svg"):
        _assert_no_unlisted_headers(_tracked_source_files())
