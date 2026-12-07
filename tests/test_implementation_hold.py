"""Publication uses machine holds, never prose or successful CLI exits."""

import pytest

from atc.flows.implementation_hold import UNKNOWN, reason


@pytest.mark.parametrize("label", ["needs-human", "blocked-on-question", "human-task"])
def test_a_hold_label_precedes_dependency_reads(label):
    def read(path, pages=False):
        assert not pages
        return {"state": "open", "labels": [{"name": label}]}

    assert label in reason(read, "acme/app", 7)


@pytest.mark.parametrize(
    "native,body,state,expected",
    [
        ([[{"state": "open", "labels": []}]], "", "closed", "open native"),
        ([[{"state": "closed"}]], "", "closed", ""),
        ([[]], "Blocked-by: #8", "open", "dependency acme/app#8"),
        ([[]], "Blocked-by: acme/control#8", "closed", ""),
        (None, "", "closed", UNKNOWN),
        ([[{}]], "", "closed", UNKNOWN),
        ([[]], "Blocked-by: #8", None, UNKNOWN),
        ([[]], "Blocked-by: other/private#8", "closed", UNKNOWN),
        ([[]], "Blocked: depends on #8", "open", ""),
    ],
)
def test_native_and_body_dependencies_fail_closed(native, body, state, expected):
    def read(path, pages=False):
        if pages:
            return native
        if path == "repos/acme/app/issues/7":
            return {"state": "open", "body": body, "labels": []}
        assert path.startswith("repos/acme/")
        return {"state": state, **({"labels": []} if state == "open" else {})}

    result = reason(read, "acme/app", 7)
    assert expected in result if expected else result == ""


@pytest.mark.parametrize(
    "issue", [None, {}, {"state": "open", "labels": [{"name": {}}]}]
)
def test_unknown_or_malformed_issue_withholds_publication(issue):
    assert reason(lambda *a, **k: issue, "acme/app", 7) == UNKNOWN


def test_ready_native_dependency_is_not_a_hold():
    def read(path, pages=False):
        if pages:
            return [[{"state": "open", "labels": [{"name": "release-ready"}]}]]
        return {"state": "open", "body": "", "labels": []}

    assert reason(read, "acme/app", 7) == ""


def test_ready_body_reference_is_not_a_hold():
    def read(path, pages=False):
        if pages:
            return [[]]
        if path == "repos/acme/app/issues/7":
            return {"state": "open", "body": "Blocked-by: #8", "labels": []}
        return {"state": "open", "labels": [{"name": "release-ready"}]}

    assert reason(read, "acme/app", 7) == ""


def test_unlabelled_open_dependency_still_holds():
    def read(path, pages=False):
        if pages:
            return [[{"state": "open", "labels": []}]]
        return {"state": "open", "body": "", "labels": []}

    assert reason(read, "acme/app", 7) == "open native implementation dependency"


@pytest.mark.parametrize(
    "row",
    [
        {"state": "open"},
        {"state": "open", "labels": "release-ready"},
        {"state": "open", "labels": [{}]},
    ],
)
@pytest.mark.parametrize("location", ["native", "body"])
def test_open_dependency_with_unreadable_labels_is_unverified(row, location):
    def read(path, pages=False):
        if pages:
            return [[row]] if location == "native" else [[]]
        if path == "repos/acme/app/issues/7":
            body = "Blocked-by: #8" if location == "body" else ""
            return {"state": "open", "body": body, "labels": []}
        return row

    assert reason(read, "acme/app", 7) == UNKNOWN


def test_hold_label_on_the_worked_issue_precedes_a_ready_blocker():
    def read(path, pages=False):
        assert not pages
        return {"state": "open", "labels": [{"name": "needs-human"}]}

    assert reason(read, "acme/app", 7) == "needs-human hold on issue #7"
