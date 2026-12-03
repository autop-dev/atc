"""Chat-history deletion must retain setup sessions with live work."""

from __future__ import annotations

import pytest

from atc.store import actions as outbox
from tests.conftest import requires_db
from tests.world import World

pytestmark = requires_db


@pytest.mark.parametrize("work", ["turn", "labels", "pr"])
def test_delete_setup_with_stale_state_retains_live_work(api, work):
    w = World(api)
    base = w.who.ws(f"/projects/{w.project}/authoring")
    created = w.who.post(base, json={"kind": "setup"})
    assert created.status_code == 201
    sid = created.json()["id"]
    target = f"setup:{sid}"
    if work == "turn":
        job = w.create(kind="noop")
        api.db.execute(
            "UPDATE jobs SET kind = 'setup_turn', target = %s WHERE id = %s",
            (target, job["id"]),
        )
    else:
        with api.db.transaction() as conn:
            outbox.plan(
                conn,
                w.workspace_id,
                w.project,
                target,
                [outbox.Planned(f"setup_{work}", f"{target}:{work}")],
            )

    response = w.who.delete(f"{base}/{sid}")

    assert response.status_code == 409
    assert response.json()["error"] == "busy"
    assert w.who.get(f"{base}/{sid}").json()["state"] == "open"
    with api.db.transaction() as conn:
        if work == "turn":
            conn.execute(
                "UPDATE jobs SET state = 'succeeded' WHERE id = %s", (job["id"],)
            )
        else:
            conn.execute(
                "UPDATE plane_actions SET state = 'done' WHERE group_key = %s",
                (target,),
            )
    assert w.who.delete(f"{base}/{sid}").status_code == 204
    assert w.who.get(f"{base}/{sid}").status_code == 404
