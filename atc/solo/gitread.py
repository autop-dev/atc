"""Bounded, read-only access to a registered Solo git directory."""

from __future__ import annotations

import os
import re
import subprocess

from atc.github.client import GitHubError, GitHubRefused, GitHubUnavailable

_SUBCOMMANDS = {
    "cat-file",
    "diff",
    "for-each-ref",
    "merge-base",
    "rev-list",
    "rev-parse",
    "show",
}
COMMIT_FORMAT = "%H%x00%P%x00%aI%x00%cI%x00%B"
_FIXED_ARGUMENTS = {
    "cat-file": {"blob", "tree"},
    "diff": {"-z", "--name-status", "--numstat"},
    "rev-list": {"--count", "--left-right", "--reverse"},
    "show": {"-s", f"--format={COMMIT_FORMAT}"},
}
_NOT_FOUND = re.compile(
    rb"unknown (?:object|revision)|not a valid object|invalid object name|"
    rb"bad object|does not exist in|exists on disk, but not in|"
    rb"needed a single revision",
    re.IGNORECASE,
)
_OPEN_ERROR = re.compile(
    rb"unable to open|could not open|cannot open|permission denied|"
    rb"operation not permitted",
    re.IGNORECASE,
)


def validate(value: str) -> None:
    """Refuse an untrusted ref, SHA or path before it reaches argv."""
    if (
        not value
        or value.startswith("-")
        or "\0" in value
        or "\n" in value
        or ":" in value
        or ".." in value.split("/")
    ):
        raise GitHubRefused("local git read argument")


def _validate_argument(subcommand: str, index: int, value: str) -> None:
    if value in _FIXED_ARGUMENTS.get(subcommand, set()):
        return
    if subcommand == "cat-file" and index == 2 and ":" in value:
        ref, separator, path = value.partition(":")
        if not separator or ":" in path:
            raise GitHubRefused("local git read argument")
        validate(ref)
        validate(path)
        return
    validate(value)
    for separator in ("...", ".."):
        if separator in value:
            left, right = value.split(separator, 1)
            validate(left)
            validate(right)
            return


def run(git_dir: str, *args: str, cap: int | None = None) -> bytes:
    """Run one allowed git read with isolated configuration and bounded output."""
    # A second ref would turn symbolic-ref into a write.
    if args != ("symbolic-ref", "HEAD") and (not args or args[0] not in _SUBCOMMANDS):
        raise GitHubRefused("local git subcommand")
    if cap is not None and (type(cap) is not int or cap < 0):
        raise GitHubRefused("local git output cap")
    for index, value in enumerate(args[1:], 1):
        _validate_argument(args[0], index, value)
    if not os.path.isdir(git_dir):
        raise GitHubUnavailable(0, "local git directory")

    try:
        result = subprocess.run(
            ["git", "--git-dir", git_dir, *args],
            shell=False,
            env={
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_NO_LAZY_FETCH": "1",
                "GIT_TERMINAL_PROMPT": "0",
            },
            cwd=git_dir,
            capture_output=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitHubUnavailable(0, f"local git {args[0]}") from exc
    if args[0] == "for-each-ref" and result.stderr:
        raise GitHubUnavailable(0, "local git for-each-ref")
    if result.returncode:
        if args[0] == "merge-base" and result.returncode == 1:
            raise GitHubError(404, "local git merge-base")
        if _OPEN_ERROR.search(result.stderr):
            error = GitHubUnavailable
        elif _NOT_FOUND.search(result.stderr):
            error = GitHubError
        else:
            error = GitHubUnavailable
        raise error(404 if error is GitHubError else 0, f"local git {args[0]}")
    return result.stdout if cap is None else result.stdout[: cap + 1]
