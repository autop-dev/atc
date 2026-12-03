"""Build a setup conversation turn (control spec 044 US2).

Setup turns share spec 042's transcript, route, runner pin and queue path.
Their packet adds the current setup facts and the two templates pinned in the
public skills repository; no GitHub credential or authenticated URL is kept.
"""

from __future__ import annotations

import dataclasses
import threading
from typing import Any

from atc import protocol
from atc.db import Rejected
from atc.flows import authoring, setup_facts
from atc.github import queries
from atc.services import Services
from atc.store.authoring import Session
from atc.store.records import JobRecord, Project
from atc.store.workspace import WorkspaceStore

KIND = "setup_turn"
SKILLS_REPO = "autop-dev/skills"
TEMPLATE_PATHS = (
    "templates/control-repo/AGENTS.md.tmpl",
    "templates/control-repo/.specify/memory/constitution.md.tmpl",
)

_template_cache: dict[str, dict[str, str]] = {}
_template_lock = threading.Lock()


def _templates(
    svc: Services, store: WorkspaceStore, project: Project
) -> dict[str, str]:
    ref = setup_facts.SETUP_SCAFFOLD_REF
    if not ref:
        raise Rejected("the setup scaffold is not pinned")
    with _template_lock:
        cached = _template_cache.get(ref)
        if cached is not None:
            return dict(cached)
        installation = store.org(project.account_id).installations.get("atc")
        if installation is None or installation.status != "active":
            raise Rejected("the setup scaffold is unreadable")
        out: dict[str, str] = {}
        for path in TEMPLATE_PATHS:
            text = queries.repo_file(
                svc.apps,
                svc.github,
                installation.installation_id,
                SKILLS_REPO,
                path,
                ref,
            )
            if text is None:
                raise Rejected(f"the setup scaffold is missing {path}")
            out[path] = text
        _template_cache[ref] = out
        return dict(out)


def build_turn_job(
    svc: Services,
    session: Session,
    project: Project,
    *,
    person_seq: int,
    conn: Any = None,
) -> JobRecord:
    """Build one setup turn from the same locked session as authoring."""
    base = authoring.build_turn_job(
        svc,
        session,
        project,
        person_seq=person_seq,
        conn=conn,
        min_protocol=protocol.SETUP_TURN,
    )
    store = WorkspaceStore(svc.database(), project.workspace_id)
    templates = _templates(svc, store, project)
    packet = dict(base.packet)
    packet.update(
        kind="setup",
        prompt_append="",
        facts=setup_facts.collect(svc, store, project),
        scaffold={
            "ref": setup_facts.SETUP_SCAFFOLD_REF,
            "version": setup_facts.SETUP_SCAFFOLD_VERSION,
            "templates": templates,
        },
        discarded_plan=bool((session.proposal or {}).get("discarded"))
        and session.state == "open",
        min_protocol=protocol.SETUP_TURN,
    )
    packet.pop("authoring_branch", None)
    packet.pop("discarded_proposal", None)
    return dataclasses.replace(
        base,
        kind=KIND,
        target=f"setup:{session.id}",
        idempotency_key=f"setup:{session.id}:{int(person_seq)}",
        priority="P1",
        packet=packet,
    )
