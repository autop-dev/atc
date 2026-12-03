"""Missing-gate recovery must preserve later or unprovable label holds."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from atc import actions
from atc.flows import declared_gates
from atc.github.client import GitHubError

BOT = "autop-atc[bot]"
HEAD = "a" * 40


def _event(event_id=10, actor=BOT, transition="labeled"):
    return {
        "id": event_id,
        "event": transition,
        "label": {"name": "needs-human"},
        "actor": {"login": actor},
    }


@pytest.mark.parametrize(
    ("later_events", "removed"),
    [
        ([], True),
        ([{"event": "commented"}], True),
        ([_event(11, "alice", "unlabeled"), _event(12, "alice")], False),
        ([_event(11, "alice", "unlabeled"), _event(12)], False),
        ([_event(11, "alice", "unlabeled")], False),
        ([_event(None)], False),
    ],
    ids=["owned", "comment", "human-reapplied", "bot-reapplied", "removed", "no-id"],
)
def test_recovery_removes_only_the_original_label_application(later_events, removed):
    client = MagicMock()
    client.request.return_value.json.return_value = {"head": {"sha": HEAD}}
    client.paginate_list.return_value = [_event(), *later_events]
    db = MagicMock()
    conn = db.transaction.return_value.__enter__.return_value
    conn.execute.return_value.fetchall.return_value = [
        {"reason": declared_gates.POLICY, "evidence": {"head": HEAD}}
    ]
    ctx = SimpleNamespace(
        svc=SimpleNamespace(github=client, database=lambda: db),
        token="test-token",
        repo="acme/app",
        bot=BOT,
    )
    action = SimpleNamespace(
        workspace_id="workspace",
        project_id="project",
        number=21,
        payload={
            "label": "needs-human",
            "owned_escalation": {
                "head": HEAD,
                "policy_id": declared_gates.POLICY,
                "label_event_id": 10,
            },
        },
    )

    if removed:
        actions._unlabel(ctx, action)
    else:
        with pytest.raises(actions._Skip, match="label application is no longer owned"):
            actions._unlabel(ctx, action)

    deletes = [
        call for call in client.request.call_args_list if call.args[0] == "DELETE"
    ]
    assert len(deletes) == int(removed)


@pytest.mark.parametrize("history", ["empty", "unavailable", "truncated"])
def test_unproven_label_ownership_is_not_claimed(history):
    client = MagicMock()
    client.paginate_list.return_value = []
    if history == "unavailable":
        client.paginate_list.side_effect = GitHubError(403, "timeline")
    elif history == "truncated":
        client.paginate_list.return_value = [{"event": "commented"}] * 1000 + [_event()]

    assert declared_gates.label_event(client, "test-token", "acme/app", 21, BOT) is None
