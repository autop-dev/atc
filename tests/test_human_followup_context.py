"""The post-release follow-up source bundle (control spec 023, US1).

`build_context` freezes the epic body and comments, its pinned `spec.md` and
every exact release PR's body and comments into one bounded, cited bundle,
or refuses with one bounded note. Reads only: the fake answers GET alone.
"""

from __future__ import annotations

import types
from contextlib import nullcontext
from typing import Any

import httpx
import pytest

from atc.flows import human_followup_context as ctx
from atc.flows import release_set
from atc.flows.deploy_gate import MARKER as DEPLOY_MARKER
from atc.github.client import GitHubClient

SHA = "c" * 40
FEATURE = "specs/023-post-release-human-followups"
SPEC_LINE = f"Spec: acme/control@{SHA}:{FEATURE}/spec.md"
BRANCH = "epic/023-post-release-human-followups"
EPIC = ("acme/control", 14)
SECRET = "ghp_" + "S" * 36
SPEC_MD = "# Spec\n\nAfter release, an operator must tag v2.\n"


class _App:
    def installation_token(self, installation_id: int, *, repository_ids) -> Any:
        assert len(repository_ids) == 1
        return types.SimpleNamespace(token="inst-token")


def _comment(
    cid: int, body: str, login: str = "example-user", bot: bool = False
) -> dict:
    return {
        "id": cid,
        "user": {"login": login, "type": "Bot" if bot else "User"},
        "html_url": f"https://github.com/x/y/issues/1#issuecomment-{cid}",
        "body": body,
    }


class Fake:
    def __init__(self) -> None:
        self.issues: dict[tuple[str, int], dict] = {}
        self.comments: dict[tuple[str, int], list] = {}
        self.pulls: dict[tuple[str, int], dict] = {}
        self.files: dict[tuple[str, str, str], str] = {}
        self.status: dict[str, int] = {}  # path (+ "?page=N") → error status
        self.methods: list[str] = []
        self.repo_moved: dict[str, int] = {}

    def pull(self, repo: str, n: int, *, merged: bool = False, body: str = "") -> dict:
        self.pulls[(repo, n)] = p = {
            "number": n,
            "state": "closed" if merged else "open",
            "draft": False,
            "merged_at": "2026-10-09T00:00:00Z" if merged else None,
            "body": body or f"Release of {repo}.",
            "user": {"login": "autop-coder[bot]"},
            "head": {"sha": f"{n:040d}", "ref": BRANCH, "repo": {"full_name": repo}},
            "base": {"ref": "main", "repo": {"full_name": repo}},
        }
        self.comments.setdefault((repo, n), [])
        return p

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.methods.append(request.method)
        path, page = request.url.path, request.url.params.get("page", "1")
        for key in (path, f"{path}?page={page}"):
            if key in self.status:
                return httpx.Response(self.status[key], json={"message": "x"})
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        if len(parts) == 4:
            moved = self.repo_moved.get(repo)
            if moved is not None:
                return httpx.Response(
                    301,
                    headers={
                        "Location": f"https://api.github.test/repositories/{moved}"
                    },
                )
            return httpx.Response(404, json={"message": "Not Found"})
        if parts[4] == "contents":
            text = self.files.get(
                (repo, request.url.params["ref"], "/".join(parts[5:]))
            )
            return httpx.Response(200, text=text) if text else httpx.Response(404)
        key = (repo, int(parts[5]))
        if parts[4] == "pulls" and key in self.pulls:
            return httpx.Response(200, json=self.pulls[key])
        if parts[4] == "issues" and len(parts) == 6 and key in self.issues:
            return httpx.Response(200, json=self.issues[key])
        if parts[4] == "issues" and parts[-1] == "comments":
            items, n = self.comments.get(key, []), int(page)
            return httpx.Response(200, json=items[(n - 1) * 100 : n * 100])
        return httpx.Response(404, json={"message": "Not Found"})


def _world(body: str = f"Ship it.\n\n{SPEC_LINE}\n") -> Fake:
    fake = Fake()
    fake.issues[EPIC] = {
        "number": 14,
        "body": body,
        "user": {"login": "example-user"},
        "html_url": "https://github.com/acme/control/issues/14",
    }
    fake.comments[EPIC] = [
        _comment(101, "Remember to rotate DNS after the release."),
        _comment(102, "Coder: run the live smoke test once deployed.", "c[bot]", True),
        _comment(
            103, "Table\n" + release_set.marker("acme/control#14"), "a[bot]", True
        ),
    ]
    fake.files[("acme/control", SHA, f"{FEATURE}/spec.md")] = SPEC_MD
    return fake


def _build(fake: Fake, releases: list[dict]) -> tuple[dict | None, str]:
    repos = {
        name: index
        for index, name in enumerate(
            ("acme/app", "acme/atc", "acme/runner", "acme/web"), 8403
        )
    } | {"acme/control": 8402}
    conn = types.SimpleNamespace(
        execute=lambda _sql, params: types.SimpleNamespace(
            fetchone=lambda: {"id": repos[params[1]]} if params[1] in repos else None
        )
    )
    svc = types.SimpleNamespace(
        database=lambda: types.SimpleNamespace(transaction=lambda: nullcontext(conn)),
        apps={"atc": _App()},
        github=GitHubClient(transport=httpx.MockTransport(fake.handler)),
    )
    return ctx.build_context(
        svc,
        7,
        "acme/control",
        8402,
        epic_repo=EPIC[0],
        epic_number=EPIC[1],
        branch=BRANCH,
        releases=releases,
    )


def _member(repo: str, n: int, **extra: Any) -> dict:
    return {"repo": repo, "pr": n, "base": "main"} | extra


def test_single_release_context_includes_all_sources():
    fake = _world()
    fake.pull("acme/app", 5, body=f"Release notes. Leaked {SECRET} here.")
    fake.comments[("acme/app", 5)] = [
        _comment(201, "After merge, publish the tag v2.0.0."),
        _comment(202, "Hand-off: an operator must flip the flag.", "c[bot]", True),
        _comment(203, f"{DEPLOY_MARKER}\n**Deploy blockers open.**", "a[bot]", True),
        _comment(204, "Escalation: rotate the key.\n<!-- autop-review-request k -->")
        | {"user": {"login": "a[bot]", "type": "Bot"}},
        _comment(205, "Old note from a deleted account.") | {"user": None},
    ]
    bundle, note = _build(fake, [_member("acme/app", 5, head=f"{5:040d}")])

    assert note == "" and bundle is not None
    assert [s["id"] for s in bundle["sources"]] == [
        "issue:acme/control#14:body",
        "issue:acme/control#14:comment:101",
        "issue:acme/control#14:comment:102",
        f"spec:acme/control@{SHA}:{FEATURE}/spec.md",
        "pr:acme/app#5:body",
        "pr:acme/app#5:comment:201",
        "pr:acme/app#5:comment:202",
        "pr:acme/app#5:comment:204",
        "pr:acme/app#5:comment:205",
    ]
    by_id = {s["id"]: s for s in bundle["sources"]}
    assert by_id["issue:acme/control#14:comment:102"]["author"] == "c[bot]"
    assert by_id["pr:acme/app#5:body"]["author"] == "autop-coder[bot]"
    assert by_id["pr:acme/app#5:comment:205"]["author"] == "ghost"
    assert by_id[f"spec:acme/control@{SHA}:{FEATURE}/spec.md"]["text"] == SPEC_MD
    assert SECRET not in by_id["pr:acme/app#5:body"]["text"]
    assert "[redacted]" in by_id["pr:acme/app#5:body"]["text"]
    assert bundle["releases"] == [
        {
            "repo": "acme/app",
            "number": 5,
            "head": f"{5:040d}",
            "base": "main",
            "state": "OPEN",
        }
    ]
    assert bundle["spec"] == f"spec:acme/control@{SHA}:{FEATURE}/spec.md"
    assert bundle["digest"].startswith("sha256:")
    again, _ = _build(fake, [_member("acme/app", 5)])
    assert again == bundle  # stable ids and digest
    assert set(fake.methods) == {"GET"}


def test_multi_release_context_includes_every_pr():
    fake = _world(body="An epic without a pin.")
    fake.pull("acme/atc", 1)
    fake.pull("acme/runner", 2)
    fake.pull("acme/web", 3, merged=True)
    fake.comments[("acme/web", 3)] = [_comment(301, "Smoke-test the console.")]
    releases = [
        _member("acme/web", 3),
        _member("acme/atc", 1),
        _member("acme/runner", 2),
        _member("acme/atc", 1),  # the same exact PR once
    ]
    bundle, note = _build(fake, releases)

    assert note == "" and bundle is not None
    assert bundle["spec"] is None
    assert [(r["repo"], r["number"], r["state"]) for r in bundle["releases"]] == [
        ("acme/atc", 1, "OPEN"),
        ("acme/runner", 2, "OPEN"),
        ("acme/web", 3, "MERGED"),
    ]
    ids = [s["id"] for s in bundle["sources"]]
    pr_bodies = [i for i in ids if i.startswith("pr:") and i.endswith(":body")]
    assert sorted(pr_bodies) == [
        "pr:acme/atc#1:body",
        "pr:acme/runner#2:body",
        "pr:acme/web#3:body",
    ]
    assert len(ids) == len(set(ids))
    assert "pr:acme/web#3:comment:301" in ids
    again, _ = _build(fake, list(reversed(releases)))
    assert again == bundle  # the digest does not depend on member order


def _many(n: int) -> list[dict]:
    return [_comment(1000 + i, f"note {i}") for i in range(n)]


def _wrong_ref(f: Fake) -> None:
    f.pulls[("acme/app", 5)]["head"]["ref"] = "feat/other"


def _fork(f: Fake) -> None:
    f.pulls[("acme/app", 5)]["head"]["repo"]["full_name"] = "evil/app"


def _wrong_base(f: Fake) -> None:
    f.pulls[("acme/app", 5)]["base"]["ref"] = "develop"


def _closed(f: Fake) -> None:
    f.pulls[("acme/app", 5)]["state"] = "closed"


def _draft(f: Fake) -> None:
    f.pulls[("acme/app", 5)]["draft"] = True


def _big_body(f: Fake) -> None:
    f.pulls[("acme/app", 5)]["body"] = SECRET + "x" * (ctx.SOURCE_MAX + 1)


def _big_bundle(f: Fake) -> None:
    f.comments[("acme/app", 5)] = [_comment(i, "y" * 46_000) for i in (1, 2, 3)]


def _split_101(f: Fake) -> None:
    f.comments[EPIC] = _many(60)
    f.comments[("acme/app", 5)] = _many(41)


def _malformed(f: Fake) -> None:
    f.comments[("acme/app", 5)] = [{"user": {"login": "x"}, "body": "no id"}]


def _ghost(f: Fake) -> None:
    f.comments[("acme/app", 5)] = [{"id": 1, "user": "ghost", "body": "x"}]


def _invalid_pin(f: Fake) -> None:
    f.issues[EPIC]["body"] = f"Spec: acme/other@{SHA}:{FEATURE}/spec.md"


def _garbled_pin(f: Fake) -> None:
    f.issues[EPIC]["body"] = "Spec: see the control repo"


def _missing_spec(f: Fake) -> None:
    f.files.clear()


def _pr_body_absent(f: Fake) -> None:
    del f.pulls[("acme/app", 5)]["body"]


def _epic_body_absent(f: Fake) -> None:
    del f.issues[EPIC]["body"]


CASES = {
    "missing": (lambda f: f.pulls.clear(), "unreadable (404)"),
    "unreadable": (
        lambda f: f.status.update({"/repos/acme/app/pulls/5": 502}),
        "unreadable (502)",
    ),
    "wrong-head-ref": (_wrong_ref, "wrong-head"),
    "wrong-head-repo": (_fork, "wrong-head"),
    "wrong-base": (_wrong_base, "wrong-base"),
    "closed-unmerged": (_closed, "closed-unmerged"),
    "draft": (_draft, "not-ready"),
    "oversized-source": (_big_body, "larger than 49152 bytes"),
    "oversized-bundle": (_big_bundle, "larger than 131072 bytes"),
    "101st-comment": (
        lambda f: f.comments.update({EPIC: _many(101)}),
        "more than 100 discussion comments at acme/control#14",
    ),
    "101st-across": (_split_101, "(reached at acme/app#5)"),
    "malformed-page": (_malformed, "comments of acme/app#5 are unreadable (200)"),
    "malformed-user": (_ghost, "comments of acme/app#5 are unreadable (200)"),
    "failed-page": (
        lambda f: f.status.update({"/repos/acme/control/issues/14/comments": 500}),
        "comments of acme/control#14 are unreadable (500)",
    ),
    "invalid-pin": (_invalid_pin, "not this project's control repo"),
    "garbled-pin": (_garbled_pin, "not a valid pin"),
    "unreadable-spec": (_missing_spec, "is unreachable"),
    "unreadable-epic": (lambda f: f.issues.clear(), "GitHub read failed (404)"),
    "pr-body-absent": (_pr_body_absent, "acme/app#5 is body-missing"),
    "pr-body-not-text": (
        lambda f: f.pulls[("acme/app", 5)].update({"body": 7}),
        "acme/app#5 is body-missing",
    ),
    "epic-body-absent": (
        _epic_body_absent,
        "the epic acme/control#14 was read without its body",
    ),
    "epic-body-not-text": (
        lambda f: f.issues[EPIC].update({"body": ["x"]}),
        "the epic acme/control#14 was read without its body",
    ),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_incomplete_context_fails_closed(case):
    fake = _world()
    fake.pull("acme/app", 5)
    fake.pull("acme/web", 3, merged=True)
    mutate, expected = CASES[case]
    mutate(fake)
    bundle, note = _build(fake, [_member("acme/web", 3), _member("acme/app", 5)])

    assert bundle is None
    assert note.startswith("Post-release follow-up analysis deferred for ")
    assert expected in note
    assert len(note) <= ctx.NOTE_MAX
    assert SECRET not in note
    assert set(fake.methods) == {"GET"}


def test_null_bodies_are_empty_sources():
    """GitHub answers `"body": null` for an empty epic or PR description: a
    complete read with empty text, unlike an absent field."""
    fake = _world()
    fake.issues[EPIC]["body"] = None
    fake.pull("acme/app", 5)["body"] = None
    bundle, note = _build(fake, [_member("acme/app", 5)])
    assert note == "" and bundle is not None
    by_id = {s["id"]: s for s in bundle["sources"]}
    assert by_id["issue:acme/control#14:body"]["text"] == ""
    assert by_id["pr:acme/app#5:body"]["text"] == ""
    assert bundle["spec"] is None


def test_wrong_head_sha_and_foreign_release_refuse():
    fake = _world()
    fake.pull("acme/app", 5)
    bundle, note = _build(fake, [_member("acme/app", 5, head="f" * 40)])
    assert bundle is None and "wrong-head" in note
    for foreign in ("evil/app", "acme/", "acme", "acme/.."):
        bundle, note = _build(fake, [_member(foreign, 5)])
        assert bundle is None and "not an exact project PR" in note
    fake.pull("acme/app", 6)
    bundle, note = _build(fake, [_member("acme/app", 5), _member("acme/app", 6)])
    assert bundle is None and "more than one release PR" in note
    bundle, note = _build(fake, [])
    assert bundle is None and "names no PR" in note


def test_machine_status_comments_do_not_spend_the_comment_limit():
    fake = _world(body="Unpinned.")
    fake.comments[EPIC] = _many(90)
    fake.pull("acme/app", 5)
    status = [
        _comment(5000 + i, f"x\n<!-- autop-ci-rerun {i} -->", "a[bot]", True)
        for i in range(20)
    ]
    fake.comments[("acme/app", 5)] = status + _many(5)
    bundle, note = _build(fake, [_member("acme/app", 5)])
    assert note == "" and bundle is not None
    assert sum(s["kind"] == "comment" for s in bundle["sources"]) == 95


def test_epic_pin_forms():
    fake = _world(body=f"Spec: TBD\nSpec: acme/control@{SHA}:spec.md  # root\n")
    fake.files[("acme/control", SHA, "spec.md")] = SPEC_MD
    fake.pull("acme/app", 5)
    bundle, note = _build(fake, [_member("acme/app", 5)])
    assert note == "" and bundle is not None
    assert bundle["spec"] == f"spec:acme/control@{SHA}:spec.md"
    fake.issues[EPIC]["body"] = f"Spec: acme/control@{SHA}:nope/spec.md"
    bundle, note = _build(fake, [_member("acme/app", 5)])
    assert bundle is None and "user-story-0" not in note and "unreachable" in note
    fake.pulls[("acme/app", 5)] = "not a pull"
    fake.issues[EPIC]["body"] = "Unpinned."
    bundle, note = _build(fake, [_member("acme/app", 5)])
    assert bundle is None and "malformed" in note


def test_a_short_form_epic_pin_resolves():
    fake = _world(body=f"Spec: @{SHA}:{FEATURE}/spec.md")
    fake.pull("acme/app", 5)
    bundle, note = _build(fake, [_member("acme/app", 5)])
    assert note == "" and bundle is not None
    assert bundle["spec"] == f"spec:acme/control@{SHA}:{FEATURE}/spec.md"


def test_an_old_form_epic_pin_resolves_by_repository_id():
    fake = _world(body=f"Spec: old-owner/control@{SHA}:{FEATURE}/spec.md")
    fake.repo_moved["old-owner/control"] = 8402
    fake.pull("acme/app", 5)
    bundle, note = _build(fake, [_member("acme/app", 5)])
    assert note == "" and bundle is not None
    assert bundle["spec"] == f"spec:acme/control@{SHA}:{FEATURE}/spec.md"


def test_conflicting_member_and_spec_source_id():
    fake = _world(body=f"Spec: acme/control@{SHA}:{FEATURE}/plan.md")
    fake.pull("acme/app", 5)
    bundle, note = _build(fake, [_member("acme/app", 5)])
    assert note == "" and bundle is not None
    assert bundle["spec"] == f"spec:acme/control@{SHA}:{FEATURE}/spec.md"
    twice = [_member("acme/app", 5), _member("acme/app", 5, base="release")]
    bundle, note = _build(fake, twice)
    assert bundle is None and "listed with two targets" in note
