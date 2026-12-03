"""Pure packet-context tests for control spec 071 US2."""

from atc.flows.epic import EXCERPT_BYTES, epic_context


def test_epic_context_strips_machine_lines_and_comments():
    epic = {
        "title": "Fallback-runtime claims",
        "body": (
            "Delivers X.\n\n<!-- autop:x -->\n## Stories\n"
            "- [ ] acme/app — US1\n\nIntegration branch: epic/x\n"
            "Integration repositories: acme/app\nRelease order: acme/app\n"
            "Blocked-by: acme/app#9\n"
            "Spec: acme/control@abc:specs/x/spec.md#user-story-1"
        ),
    }

    assert epic_context(epic) == {
        "epic_title": "Fallback-runtime claims",
        "epic_excerpt": "Delivers X.\n\n## Stories\n- [ ] acme/app — US1",
    }


def test_epic_context_bounds_and_redacts():
    token = "ghp_" + "a" * 36
    body = token + " " + "界" * 1_653
    assert len(body.encode()) == 5_000

    context = epic_context({"title": "a" * 300, "body": body})

    assert context["epic_title"] == "a" * 256 + "…[truncated]"
    encoded = context["epic_excerpt"].encode()
    assert len(encoded) <= EXCERPT_BYTES
    assert encoded.decode() == context["epic_excerpt"]
    assert context["epic_excerpt"].endswith("…[truncated]")
    assert "[redacted]" in context["epic_excerpt"]
    assert "ghp_" not in context["epic_title"] + context["epic_excerpt"]
    assert epic_context({"title": token})["epic_title"] == "[redacted]"


def test_epic_context_empty_inputs():
    assert epic_context({"title": None, "body": ""}) == {
        "epic_title": "",
        "epic_excerpt": "",
    }
    assert epic_context(
        {
            "body": (
                "Spec: x\nBlocked by: #1\nIntegration branch: epic/x\n"
                "Integration repositories: acme/app\nRelease order: acme/app"
            )
        }
    ) == {"epic_title": "", "epic_excerpt": ""}


def test_epic_context_removes_multiline_comments_and_indented_lowercase_lines():
    context = epic_context(
        {"body": "Keep this.\n<!-- a\nb -->\n  blocked-by: #3\nStill here."}
    )

    assert context == {
        "epic_title": "",
        "epic_excerpt": "Keep this.\n\nStill here.",
    }
