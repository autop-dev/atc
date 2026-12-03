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
        ([[{"state": "open"}]], "", "closed", "open native"),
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
        return {"state": state}

    result = reason(read, "acme/app", 7)
    assert expected in result if expected else result == ""


@pytest.mark.parametrize(
    "issue", [None, {}, {"state": "open", "labels": [{"name": {}}]}]
)
def test_unknown_or_malformed_issue_withholds_publication(issue):
    assert reason(lambda *a, **k: issue, "acme/app", 7) == UNKNOWN
