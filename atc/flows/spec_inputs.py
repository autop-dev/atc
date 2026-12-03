"""Declared spec inputs: the optional `inputs.json` of a pinned feature
(control spec 005, US1).

A feature may need more than its four documents — a source SVG, a contract —
that live only in the private control repo. The runner's per-job Coder token
cannot read that repo (D33), so the plane reads what the feature declares, at
the same pinned SHA and with the same ATC App authority as the spec itself,
and ships the text in `spec.files`. The runner revalidates the same contract
before staging (`autop_runner/executor/spec_inputs.py`).

    {"version": 1, "files": [{"path": "inputs/tower.svg", "sha256": "<hex>"}]}

Paths are feature-relative under `inputs/` or `contracts/`. Each file is hashed
as raw bytes, then decoded as strict UTF-8 — no newline normalisation, no
replacement characters. A missing manifest is legacy four-document mode only
on a confirmed 404; every other failure is a bounded error naming the reason
and path, never file contents. Nothing is read from any other repo or ref.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Callable
from typing import Any

from atc.github import queries

MANIFEST = "inputs.json"
VERSION = 1
MAX_MANIFEST_BYTES = 16 * 1024
MAX_FILES = 16
MAX_FILE_BYTES = 64 * 1024
MAX_TOTAL_BYTES = 256 * 1024
MAX_PATH_CHARS = 240
ROOTS = ("inputs", "contracts")
MAX_NAME_BYTES = 255  # NAME_MAX of the runner's disk, per component
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
# Control, format (bidi overrides), line/paragraph separators, private-use
# and unassigned code points: never in a staged name or a diagnostic.
_HIDDEN = frozenset({"Cc", "Cf", "Zl", "Zp", "Co", "Cn"})


class SpecInputError(ValueError):
    """A declaration or a declared file the job must not run with."""


def _label(path: Any) -> str:
    """A path for a diagnostic: bounded and printable, whatever was declared."""
    text = path if isinstance(path, str) else type(path).__name__
    return "".join("?" if unicodedata.category(c) in _HIDDEN else c for c in text)[
        :MAX_PATH_CHARS
    ]


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    doc = dict(pairs)
    if len(doc) != len(pairs):  # json keeps the last; a reader may see the first
        raise SpecInputError(f"{MANIFEST} repeats a key")
    return doc


def check_path(path: Any) -> str:
    """The declared path, or SpecInputError: a nonempty POSIX relative path of
    at most 240 characters under `inputs/` or `contracts/`."""
    if not isinstance(path, str) or not path:
        raise SpecInputError("a declared input path is not a nonempty string")
    try:
        # First: a lone surrogate (`\ud800` in JSON) is no name, and must not
        # reach a diagnostic (the packet is jsonb).
        path.encode("utf-8")
    except UnicodeEncodeError:
        raise SpecInputError("declared input path is not UTF-8") from None
    if len(path) > MAX_PATH_CHARS:
        raise SpecInputError(f"declared input path is too long: {_label(path)}")
    parts = path.split("/")
    if (
        "\\" in path
        or any(unicodedata.category(c) in _HIDDEN for c in path)
        or not queries.plain_path(path)
        or any(len(part.encode()) > MAX_NAME_BYTES for part in parts)
        # Git metadata would make a staged directory a repository of its own.
        or any(part.casefold() == ".git" for part in parts)
    ):
        raise SpecInputError(f"declared input path is unsafe: {_label(path)}")
    # The four documents and the manifest sit at the feature root, so this
    # rule is also what keeps a declaration from overwriting them.
    if len(parts) < 2 or parts[0] not in ROOTS:
        raise SpecInputError(
            f"declared input path is not under inputs/ or contracts/: {_label(path)}"
        )
    return path


def parse_manifest(raw: bytes) -> list[tuple[str, str]]:
    """The manifest's (path, sha256) entries, or SpecInputError."""
    if len(raw) > MAX_MANIFEST_BYTES:
        raise SpecInputError(f"{MANIFEST} exceeds {MAX_MANIFEST_BYTES} bytes")
    try:
        doc = json.loads(
            raw.decode("utf-8", errors="strict"), object_pairs_hook=_no_duplicate_keys
        )
    except SpecInputError:
        raise
    except (ValueError, RecursionError):  # also UnicodeDecodeError
        raise SpecInputError(f"{MANIFEST} is not valid UTF-8 JSON") from None
    if not isinstance(doc, dict) or set(doc) != {"version", "files"}:
        raise SpecInputError(f"{MANIFEST} must be an object of version and files")
    if type(doc["version"]) is not int or doc["version"] != VERSION:
        raise SpecInputError(f"{MANIFEST} version is not {VERSION}")
    files = doc["files"]
    if not isinstance(files, list) or not files:
        raise SpecInputError(f"{MANIFEST} files must be a nonempty list")
    if len(files) > MAX_FILES:
        raise SpecInputError(f"{MANIFEST} declares more than {MAX_FILES} files")
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for entry in files:
        if not isinstance(entry, dict) or set(entry) != {"path", "sha256"}:
            raise SpecInputError(f"{MANIFEST} entries must be objects of path, sha256")
        path = check_path(entry["path"])
        digest = entry["sha256"]
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise SpecInputError(f"declared input has an invalid sha256: {path}")
        # Canonical caseless (Unicode 3.13 D145): one name on a normalisation-
        # or case-insensitive runner disk; and no declared file may also be
        # another one's directory.
        key = unicodedata.normalize(
            "NFD", unicodedata.normalize("NFD", path).casefold()
        )
        prefixes = {"/".join(key.split("/")[:n]) for n in range(1, key.count("/") + 1)}
        if key in seen or prefixes & seen or any(s.startswith(key + "/") for s in seen):
            raise SpecInputError(f"declared input path is a duplicate: {path}")
        seen.add(key)
        entries.append((path, digest))
    return entries


def resolve(read: Callable[[str, int], bytes | None]) -> dict[str, str] | None:
    """The manifest and every declared file as `{feature-relative path: text}`,
    None when the feature has no manifest (a confirmed absence), or
    SpecInputError. `read(path, cap)` returns a feature-relative file's raw
    bytes at the pin — no more than `cap` + 1 of them, so a larger file is
    never downloaded whole — None only on a confirmed 404, and raises on any
    other failure."""
    raw_manifest = read(MANIFEST, MAX_MANIFEST_BYTES)
    if raw_manifest is None:
        return None
    entries = parse_manifest(raw_manifest)
    files = {MANIFEST: raw_manifest.decode("utf-8")}
    total = 0
    for path, digest in entries:
        # Never read past what the total still allows.
        raw = read(path, min(MAX_FILE_BYTES, MAX_TOTAL_BYTES - total))
        if raw is None:
            raise SpecInputError(f"declared input is missing at the pin: {path}")
        if len(raw) > MAX_FILE_BYTES:
            raise SpecInputError(
                f"declared input exceeds {MAX_FILE_BYTES} bytes: {path}"
            )
        total += len(raw)
        if total > MAX_TOTAL_BYTES:
            raise SpecInputError(f"declared inputs exceed {MAX_TOTAL_BYTES} bytes")
        if hashlib.sha256(raw).hexdigest() != digest:
            raise SpecInputError(f"declared input does not match its sha256: {path}")
        try:
            text = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise SpecInputError(f"declared input is not UTF-8: {path}") from None
        if "\x00" in text:  # the packet is jsonb, which cannot hold NUL
            raise SpecInputError(f"declared input contains a NUL character: {path}")
        files[path] = text
    return files
