"""The post-release follow-up source bundle (control spec 023, US1).

Once an epic's final release PRs exist, the plane freezes what a person may
have written about post-release human work into one bounded, cited bundle:
the epic body and its conversation comments, the pinned `spec.md` when the
epic carries a `Spec:` line, and every release PR's body and conversation
comments. Nothing here schedules, writes to GitHub or runs a model.

* Sources carry stable ids (`issue:<repo>#<n>:body`, `…:comment:<id>`,
  `pr:<repo>#<n>:…`, `spec:<repo>@<sha>:<path>`) built from GitHub's own
  comment ids, so a later citation names exactly one source.
* Every release PR is re-read by its exact number and must come from the
  integration branch of its own repository into the base the release flow
  authorized (never one read from text), open and ready or merged.
* The spec is read only through implement's control-repo trust check
  (`resolve_spec`); a present but invalid or unreadable pin refuses.
* Text is redacted before it is serialized; substantive bot notes (a Coder's
  hand-off, a review) stay, and only bot comments carrying a known
  machine-status marker are left out.
* Incomplete evidence refuses the whole bundle instead of truncating it: a
  failed read or malformed comment page, an epic or release PR read without
  its `body` field (GitHub's `null` is an empty body, an absent field is not
  a read), more than 100 comments, a source above 48 KiB or a bundle above
  128 KiB. The refusal is one bounded, redacted note naming repositories
  and numbers, never source text.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from collections.abc import Mapping, Sequence
from typing import Any

from atc.flows import implement
from atc.flows.deploy_gate import MARKER as DEPLOY_GATE_MARKER
from atc.flows.review_context import POLICY_HOLD_MARKER
from atc.github import issues, pulls, repo_auth
from atc.github.client import GitHubError
from atc.redact import redact_text
from atc.services import Services

COMMENTS_MAX = 100
SOURCE_MAX = 48 * 1024
BUNDLE_MAX = 128 * 1024
NOTE_MAX = 500
# Bot comments that only report machine state; anything else a bot wrote
# (a Coder's hand-off, a question, a review) is a substantive source.
MACHINE_STATUS = (
    "<!-- autop-epic-release ",
    DEPLOY_GATE_MARKER,
    "<!-- autop-ci-rerun",
    "<!-- autop-review-continuity",
    "<!-- autop-review-aborted",
    "<!-- autop-mention-refused",
    POLICY_HOLD_MARKER,
    "<!-- autop-human-followups-failed:",  # human_followup_results.SIGNAL
)
_SPEC_RE = re.compile(r"^Spec:.*$", re.MULTILINE)
_FULL_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class Refused(Exception):
    """Incomplete evidence: the bundle is not built."""


def build_context(
    svc: Services,
    installation_id: int,
    control_repo: str,
    control_repo_id: int,
    *,
    epic_repo: str,
    epic_number: int,
    branch: str,
    releases: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any] | None, str]:
    """(bundle, "") or (None, note). `releases` is the release set's
    `{repo, pr, base[, head]}` per member; `base` is the authorized target.
    Reads as Autop ATC on the project's organisation."""
    try:
        return _build(
            svc,
            installation_id,
            control_repo,
            control_repo_id,
            epic_repo,
            epic_number,
            branch,
            releases,
        ), ""
    except Refused as exc:
        reason = str(exc)
    except GitHubError as exc:
        reason = f"a GitHub read failed ({exc.status})"
    except (AttributeError, KeyError, TypeError, ValueError):
        reason = "a GitHub response was malformed"
    note = f"Post-release follow-up analysis deferred for {epic_repo}#{epic_number}: "
    return None, redact_text(note + reason, max_len=NOTE_MAX)[:NOTE_MAX]


def _build(
    svc: Services,
    installation_id: int,
    control_repo: str,
    control_repo_id: int,
    epic_repo: str,
    epic_number: int,
    branch: str,
    releases: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    gh = svc.github

    def token_for_repo(repo: str) -> str:
        return repo_auth.token_for_repo(svc, installation_id, repo)

    owner = epic_repo.split("/")[0].lower()
    sources: list[dict[str, Any]] = []
    comments = 0

    def add(sid: str, kind: str, ref: str, author: str, url: str, text: str) -> None:
        if len(text.encode()) > SOURCE_MAX:
            raise Refused(f"source {sid} is larger than {SOURCE_MAX} bytes")
        text = redact_text(text, max_len=SOURCE_MAX + 1)
        if len(text.encode()) > SOURCE_MAX:
            raise Refused(f"source {sid} is larger than {SOURCE_MAX} bytes")
        sources.append(
            {"id": sid, "kind": kind, "ref": ref, "author": author, "url": url}
            | {"text": text}
        )

    def thread(prefix: str, repo: str, number: int) -> None:
        nonlocal comments
        try:
            found = issues.conversation(
                gh, token_for_repo(repo), repo, number, COMMENTS_MAX
            )
        except GitHubError as exc:
            raise Refused(
                f"the comments of {repo}#{number} are unreadable ({exc.status})"
            ) from None
        if found is None:
            raise Refused(
                f"more than {COMMENTS_MAX} discussion comments at {repo}#{number}"
            )
        for c in found:
            if c["bot"] and _machine(c["body"]):
                continue
            comments += 1
            if comments > COMMENTS_MAX:
                raise Refused(
                    f"more than {COMMENTS_MAX} discussion comments in total "
                    f"(reached at {repo}#{number})"
                )
            sid = f"{prefix}:{repo}#{number}:comment:{c['id']}"
            add(sid, "comment", f"{repo}#{number}", c["author"], c["url"], c["body"])

    epic = issues.issue(gh, token_for_repo(epic_repo), epic_repo, epic_number)
    ref = f"{epic_repo}#{epic_number}"
    if "body" not in epic or not isinstance(epic["body"], str | None):
        raise Refused(f"the epic {ref} was read without its body")
    body = epic["body"] or ""  # GitHub's null is an empty body
    author = str((epic.get("user") or {}).get("login") or "")
    add(f"issue:{ref}:body", "epic", ref, author, str(epic.get("html_url") or ""), body)
    thread("issue", epic_repo, epic_number)
    spec = _spec(svc, installation_id, control_repo, control_repo_id, body)
    if spec is not None:
        add(spec[0], "spec", spec[0].removeprefix("spec:"), "", "", spec[1])

    records: dict[tuple[str, int], dict[str, Any]] = {}
    asked: dict[tuple[str, int], tuple[str, str]] = {}

    def order(m: Mapping[str, Any]) -> tuple[str, str]:
        return str(m.get("repo") or "").lower(), str(m.get("pr"))

    for member in sorted(releases, key=order):
        repo, number = str(member.get("repo") or ""), member.get("pr")
        if (
            not _FULL_NAME_RE.fullmatch(repo)
            or repo.split("/")[1] in (".", "..")
            or repo.split("/")[0].lower() != owner
            or type(number) is not int
        ):
            raise Refused(f"release {repo}#{number} is not an exact project PR")
        want = (str(member.get("base") or ""), str(member.get("head") or ""))
        if asked.setdefault((repo.lower(), number), want) != want:
            raise Refused(f"release {repo}#{number} is listed with two targets")
        if (repo.lower(), number) in records:
            continue
        if any(k[0] == repo.lower() for k in records):
            raise Refused(f"{repo} has more than one release PR")
        try:
            record, reason = pulls.release_pull(
                gh,
                token_for_repo(repo),
                repo,
                number,
                branch=branch,
                base=want[0],
                head=want[1],
            )
        except GitHubError as exc:
            raise Refused(
                f"release PR {repo}#{number} is unreadable ({exc.status})"
            ) from None
        if record is None:
            raise Refused(f"release PR {repo}#{number} is {reason}")
        pr_body, pr_author = record.pop("body"), record.pop("author")
        pref = f"{repo}#{number}"
        url = f"{gh.web_url}/{repo}/pull/{number}"
        add(f"pr:{pref}:body", "pr", pref, pr_author, url, pr_body)
        thread("pr", repo, number)
        records[(repo.lower(), number)] = record
    if not records:
        raise Refused("the release set names no PR")

    bundle = {
        "epic": ref,
        "branch": branch,
        "spec": spec[0] if spec else None,
        "releases": [records[k] for k in sorted(records)],
        "sources": sources,
    }
    serial = _serial(bundle)
    bundle |= {"digest": "sha256:" + hashlib.sha256(serial).hexdigest()}
    if len(_serial(bundle)) > BUNDLE_MAX:
        raise Refused(f"the bundle is larger than {BUNDLE_MAX} bytes")
    return bundle


def _serial(bundle: dict[str, Any]) -> bytes:
    return json.dumps(
        bundle, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()


def _machine(body: str) -> bool:
    return any(marker in body for marker in MACHINE_STATUS)


def _spec(
    svc: Services,
    installation_id: int,
    control_repo: str,
    control_repo_id: int,
    body: str,
) -> tuple[str, str] | None:
    """(source id, spec.md) for a valid pin, None for an unpinned epic. An
    epic's pin may omit implement's `#user-story-N` anchor; the trust check
    (control repo only, plain path, exact SHA) is implement's own."""
    lines = [m.group(0).split("#")[0].rstrip() for m in _SPEC_RE.finditer(body)]
    if not lines:
        return None
    pins = [f"{x}#user-story-0" for x in lines]
    text = next((p for p in pins if implement.SPEC_LINE_RE.search(p)), "")
    spec, error = implement.resolve_spec(
        svc,
        installation_id,
        control_repo,
        text,
        control_repo_id=control_repo_id,
        spec_only=True,
    )
    if spec is None:
        error = (error or "not a valid pin").replace("#user-story-0", "")
        raise Refused(f"its pinned spec is refused: {error}")
    head, path = spec["ref_line"].removeprefix("Spec: ").split("#")[0].split(":", 1)
    return f"spec:{head}:{posixpath.join(posixpath.dirname(path), 'spec.md')}", (
        spec["files"]["spec.md"]
    )
