"""`project_audit`: one read-only analysis of a whole project (control spec 035).

The audit reads every repository of a project at once, so it can run only on
a runner that holds every clone (product repositories and the control
repository). The plane addresses the job to that runner (`packet.runner_id`,
as `prepare_repo` does, D74) and offers it only at protocol 24 (per-repository fetch tokens;
`packet.min_protocol`). Triggers: the last
clone of the project settling (`outcomes._prepare_repo` plans an `enqueue`),
a project's creation or patch with every clone already present (`plan`, a
background task), and the console (`trigger="manual"`). The automatic
trigger fires once per project: any earlier `project_audit` job, in any
state, refuses it, checked again under a per-project lock that every audit
insertion takes (`guard`).

The packet carries no token: the runner fetches with its per-job helper. The
settler re-checks every finding the runner reports (never trusting it) and
hands the survivors to `audit_actions.plan_actions` in the lease transaction;
for a private control repository it also plans the report's commit there.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
import uuid
from collections.abc import Mapping
from typing import Any

from atc import projectconfig, protocol, routing
from atc.db import Rejected
from atc.flows import audit_actions
from atc.flows.implement import CONVENTIONS
from atc.github import queries, repo_auth
from atc.github.client import GitHubError, GitHubUnavailable
from atc.redact import MARK, redact_text
from atc.services import Services
from atc.store import actions as outbox
from atc.store import intake
from atc.store.identity import valid_uuid
from atc.store.jobs import _TERMINAL_STATES
from atc.store.records import APPS, JobRecord, Project
from atc.store.runners import Runner, RunnerStore
from atc.store.workspace import WorkspaceStore

log = logging.getLogger("atc.audit")

KIND = "project_audit"
# Below 24 audit fetches cannot authenticate with a per-repository token.
MIN_PROTOCOL = protocol.PROJECT_AUDIT
PROFILE_BYTES = 8_192
REPORT_CHARS = 65_536  # the contract's report bound (64 KiB)
SEVERITIES = ("S1", "S2", "S3", "S4")
_FINGERPRINT_RE = re.compile(r"sha256:[0-9a-f]{64}")
# The runner's excerpt rule (spec 035 US3): a long opaque run mixing letters
# and digits is masked, whatever its shape, slashes included; only a verified
# fingerprint (`sha256:` and the 64 hex digits of a finding the plane
# accepts, hashed from its own fields) is kept.
_OPAQUE_RE = re.compile(r"(?<![A-Za-z0-9_+/=-])[A-Za-z0-9_+/=-]{20,}")
_HEX64_RE = re.compile(r"[0-9a-f]{64}")
# An excerpt gets the runner's own rule (plan US3 `OPAQUE`): every long run.
_EXCERPT_RE = re.compile(r"[A-Za-z0-9_+/=-]{20,}")
# A URL's whole user information component, `@` included (up to the last `@`
# of the authority): the packet carries no URL with user information (FR-011).
_USERINFO_RE = re.compile(r"(?<=://)[^/\s?#]*@")


def _packet_text(text: str, max_len: int) -> str:
    """Operator text bound for the packet: any URL user information removed,
    credential shapes and any long opaque run masked."""
    return _mask_opaque(redact_text(_USERINFO_RE.sub("", text), max_len=max_len))


def idempotency_key(project_id: str) -> str:
    """One live audit per project; a manual request retires a terminal
    predecessor under it (`followups._REPLACE_TERMINAL`)."""
    return f"{KIND}:{project_id}"


def repo_ids_of(project: Project) -> tuple[int, ...]:
    """Every repository the audit reads: the product ones, then control."""
    return (*(int(i) for i in project.repo_ids), int(project.control_repo_id))


def _servable(runner: Runner) -> bool:
    return not (
        runner.revoked_at is not None
        or runner.registered_at is None
        or runner.drain_requested
        or (runner.protocol or 0) < MIN_PROTOCOL
    )


def ready_runner(
    conn: Any, runners: RunnerStore, project: Project, runtime: str | None = None
) -> Runner | None:
    """The first servable runner (registration order) whose inventory holds
    every repository of the project and, given one, offers `runtime` (the
    claim requires it); None when there is none."""
    wanted = set(repo_ids_of(project))
    for runner in runners.runners_in(conn):
        caps = runner.capabilities
        have = {int(i) for i in caps.get("repo_ids") or ()}
        offers = runtime is None or runtime in (caps.get("runtimes") or ())
        if _servable(runner) and wanted <= have and offers:
            return runner
    return None


def _repo_rows(conn: Any, repo_ids: set[int]) -> dict[int, dict[str, Any]]:
    # `github_repos` is platform scope (D20); the ids are the project's own.
    rows = conn.execute(
        "SELECT id, account_id, full_name, default_branch, private "
        "FROM github_repos WHERE id = ANY(%s)",
        (sorted(repo_ids),),
    ).fetchall()
    return {int(r["id"]): dict(r) for r in rows}


def _owned_repos(
    conn: Any, project: Project, ids: tuple[int, ...]
) -> dict[int, dict[str, Any]]:
    """The project's repositories, ownership revalidated before queuing
    (constitution I): the organisation is still owned, and every repository
    is still the organisation's and covered by all three Apps, so a
    transferred repository never enters the packet through a runner's
    inventory. Raises `Rejected` otherwise (as `_check_binding` words it)."""
    org = conn.execute(
        "SELECT role FROM workspace_orgs WHERE workspace_id = %s AND account_id = %s",
        (project.workspace_id, project.account_id),
    ).fetchone()
    if org is None or org["role"] != "admin":
        raise Rejected("organisation ownership is not verified")
    rows = _repo_rows(conn, set(ids))
    if any(
        i not in rows or int(rows[i]["account_id"]) != int(project.account_id)
        for i in ids
    ):
        raise Rejected("every repository must belong to the project's organisation")
    uncovered = sorted(
        str(rows[i]["full_name"])
        for i in ids
        if any(intake.covering_installation(conn, app, i) is None for app in APPS)
    )
    if uncovered:
        raise Rejected(
            "install all three Autop Apps on these repositories first: "
            + ", ".join(uncovered)
        )
    return rows


def _wire(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "full_name": str(row["full_name"]),
        "default_branch": str(row["default_branch"] or "main"),
        "private": bool(row["private"]),
    }


def profile_text(
    svc: Services, installation_id: int, control: Mapping[str, Any], name: str
) -> str | None:
    """The front matter of `profile/<name>.md` at the control repository's
    default-branch head (spec 034), bounded and redacted; None when the file
    is missing, unreadable or has none. `GitHubUnavailable` propagates."""
    text = queries.repo_file(
        svc.apps,
        svc.github,
        installation_id,
        str(control["full_name"]),
        f"profile/{name}.md",
        str(control["default_branch"]),
        token=repo_auth.installation_token(
            svc,
            "atc",
            installation_id,
            repository_ids=[int(control["id"])],
        ).token,
    )
    if text is None:
        return None
    lines = text.splitlines()
    fences = [i for i, line in enumerate(lines) if line.strip() == "---"]
    if len(fences) < 2 or fences[0] != 0:  # front matter opens the file
        return None
    front = _packet_text("\n".join(lines[1 : fences[1]]), 4 * PROFILE_BYTES)
    raw = front.encode()
    if len(raw) <= PROFILE_BYTES:
        return front
    return raw[:PROFILE_BYTES].decode(errors="ignore") + "…[truncated]"


def _profiles(
    svc: Services,
    installation_id: int,
    control: Mapping[str, Any],
    repos: list[dict[str, Any]],
    trigger: str,
) -> dict[str, str]:
    out: dict[str, str] = {}
    for repo in repos:
        name = repo["full_name"].rsplit("/", 1)[-1]
        try:
            text = profile_text(svc, installation_id, control, name)
        except GitHubUnavailable as exc:
            if trigger != "auto":
                raise Rejected("GitHub unavailable; try again") from exc
            # The automatic trigger fires once: audit without the profile
            # rather than never (DECISIONS.md F035-US2-1).
            log.warning("audit: profile %s unreadable: %s", name, exc)
            continue
        except GitHubError as exc:  # e.g. a refused token mint: unreadable
            log.info("audit: profile %s unreadable: %s", name, exc)
            continue
        if text is not None:
            out[name] = text
    return out


def build_job(svc: Services, project: Project, *, trigger: str) -> JobRecord:
    """The project's audit, addressed to the runner holding every clone.
    Raises `Rejected` naming the reason: a paused project, a live audit (or,
    for the automatic trigger, any earlier one), no ready runner."""
    if project.status != "active":
        raise Rejected("the project is paused")
    db = svc.database()
    ids = repo_ids_of(project)
    cfg = projectconfig.for_project(project)
    route = routing.flow_route(cfg, "audit")
    runtime = route["full"]["provider"]
    with db.transaction() as conn:
        _refuse_earlier(conn, project, trigger)
        rows = _owned_repos(conn, project, ids)
        runners = RunnerStore(db, project.workspace_id)
        runner = ready_runner(conn, runners, project, runtime)
        if runner is None:
            raise Rejected("no runner holds every repository of this project")
        inst = intake.live_installation(conn, "atc", int(project.account_id))
    if inst is None or inst.status != "active":
        raise Rejected("install the Autop ATC App on this organisation first")
    repos = [_wire(rows[i]) for i in ids[:-1]]
    control = _wire(rows[ids[-1]])
    profiles = _profiles(svc, inst.installation_id, control, [*repos, control], trigger)
    return JobRecord(
        id=str(uuid.uuid4()),
        idempotency_key=idempotency_key(project.id),
        project_id=project.id,
        kind=KIND,
        target=f"audit:{project.slug}",
        priority="P2",
        state="queued",
        packet={
            "runner_id": runner.id,
            "min_protocol": MIN_PROTOCOL,
            "trigger": trigger,
            "floor": cfg.audit_floor(),
            "repos": repos,
            "control_repo": control,
            "profiles": profiles,
            "route": route,
            "prompt_append": _packet_text(cfg.prompt_append("audit"), REPORT_CHARS),
            "conventions": CONVENTIONS,
        },
        repo_id=None,  # the claim needs no repo capability; the packet names the runner
        runtime=runtime,
        mutating=False,
    )


def guard(conn: Any, project: Project, trigger: str) -> None:
    """Inside the transaction that inserts the job (FR-007): a per-project
    advisory lock serializes every audit insertion, automatic and manual, so
    none lands between another's check and its insert. Under it, `build_job`'s
    refusals are checked again: for the automatic trigger, a `project_audit`
    created — and even finished — since it looked; for a manual one, a live
    audit, refused naming it (S2.3) instead of being handed back."""
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"{project.workspace_id}:{idempotency_key(project.id)}",),
    )
    _refuse_earlier(conn, project, trigger)


def _refuse_earlier(conn: Any, project: Project, trigger: str) -> None:
    """A live audit refuses any trigger, naming it; any earlier audit, in any
    state, refuses the automatic one (FR-007, S2.3)."""
    earlier = conn.execute(
        "SELECT id, state FROM jobs WHERE workspace_id = %s AND project_id = %s "
        "AND kind = %s ORDER BY created_at DESC",
        (project.workspace_id, project.id, KIND),
    ).fetchall()
    if trigger == "auto" and earlier:
        raise Rejected("this project has already had its automatic audit")
    live = [r for r in earlier if r["state"] not in _TERMINAL_STATES]
    if live:
        raise Rejected(f"audit job {live[0]['id']} is already {live[0]['state']}")


def pending_projects(conn: Any, workspace_id: str, repo_id: int) -> list[str]:
    """The active projects of the workspace reading `repo_id` (a product or
    the control repository) that have no `project_audit` yet, oldest first:
    a settled clone may be the last one of any of them (S2.1)."""
    rows = conn.execute(
        "SELECT p.id FROM projects p WHERE p.workspace_id = %s "
        "AND p.status = 'active' AND (p.control_repo_id = %s OR EXISTS ("
        "SELECT 1 FROM project_repos r WHERE r.workspace_id = p.workspace_id "
        "AND r.project_id = p.id AND r.repo_id = %s)) AND NOT EXISTS ("
        "SELECT 1 FROM jobs j WHERE j.workspace_id = p.workspace_id "
        "AND j.project_id = p.id AND j.kind = %s) ORDER BY p.created_at, p.id",
        (workspace_id, repo_id, repo_id, KIND),
    ).fetchall()
    return [str(r["id"]) for r in rows]


def plan(svc: Services, workspace_id: str) -> list[JobRecord]:
    """Queue the automatic audit of every active project of the workspace
    that is ready for one. A background task after a project's creation or
    patch: it never raises into its caller, and a refusal is logged."""
    from atc.flows import followups  # followups imports this module

    created: list[JobRecord] = []
    try:
        projects = WorkspaceStore(svc.database(), workspace_id).projects()
    except Exception:
        log.exception("audit: read failed for workspace %s", workspace_id)
        return created
    for project in projects:
        if project.status != "active":
            continue
        try:
            wanted = build_job(svc, project, trigger="auto")
            job = followups.create(svc, project, wanted)
        except Rejected as exc:
            log.info("audit: project %s not queued: %s", project.id, exc)
            continue
        except Exception:
            log.exception("audit: planning failed for project %s", project.id)
            continue
        if job.id == wanted.id:
            created.append(job)
    return created


def _findings(packet: Mapping[str, Any], raw: Any) -> tuple[list[dict], int]:
    """The reported findings the plane accepts, and how many it dropped."""
    repos = [*(packet.get("repos") or ()), packet.get("control_repo") or {}]
    names = {str(r.get("full_name") or "").lower(): r.get("full_name") for r in repos}
    names.pop("", None)
    kept: list[dict] = []
    seen: set[str] = set()
    dropped = 0
    for f in raw if isinstance(raw, list) else ():
        ok = (
            isinstance(f, Mapping)
            and str(f.get("repo") or "").lower() in names
            and f.get("severity") in SEVERITIES
            and isinstance(f.get("fingerprint"), str)
            and _FINGERPRINT_RE.fullmatch(f["fingerprint"])
            and isinstance(f.get("path"), str)
            and queries.plain_path(f["path"])
            and f["fingerprint"] not in seen
        )
        if not ok:
            dropped += 1
            continue
        seen.add(f["fingerprint"])
        kept.append({**f, "repo": names[f["repo"].lower()]})  # the packet's casing
    return kept, dropped


def fingerprint_of(f: Mapping[str, Any]) -> str | None:
    """The fingerprint the runner computes for a finding (spec 035 S3.3,
    `audit_findings.fingerprint`): sha256 over the canonical JSON of the
    lower-cased repository, category and rule and the plain path; None when
    a field is not a string."""
    fields = [f.get(k) for k in ("repo", "category", "rule", "path")]
    if not all(isinstance(v, str) for v in fields):
        return None
    repo, category, rule, path = fields
    path = re.sub(r"/+", "/", path.replace("\\", "/")).rstrip("/")
    canonical = json.dumps(
        [repo.lower(), category.lower(), rule.lower(), path], separators=(",", ":")
    )
    return f"sha256:{hashlib.sha256(canonical.encode()).hexdigest()}"


def _audit_packet(
    svc: Services, workspace_id: str, job_id: str
) -> Mapping[str, Any] | None:
    """The packet of a `project_audit` job; None for any other job."""
    if not valid_uuid(job_id):  # the lease store answers the 404
        return None
    with svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT kind, packet FROM jobs WHERE workspace_id = %s AND id = %s",
            (workspace_id, job_id),
        ).fetchone()
    if row is None or row["kind"] != KIND:
        return None
    return row["packet"] or {}


def _mask_opaque(text: str, keep: frozenset[str] = frozenset()) -> str:
    def sub(m: re.Match) -> str:
        run = m[0]
        prefix = text[max(0, m.start() - 7) : m.start()]
        if prefix == "sha256:" and _HEX64_RE.fullmatch(run) and run in keep:
            return run  # a verified fingerprint, never a credential's tail
        mixed = any(c.isdigit() for c in run) and any(c.isalpha() for c in run)
        return MARK if mixed else run

    return _OPAQUE_RE.sub(sub, text)


def mask_report(
    svc: Services,
    workspace_id: str,
    job_id: str,
    detail: Mapping[str, Any],
    raw: Mapping[str, Any],
) -> Mapping[str, Any]:
    """A second line under the runner's excerpt masking, before the outcome
    is stored: every string of the outcome, keys included, has an opaque
    value no credential pattern knows masked too (SC-004), whatever field
    the runner put it in. A finding's evidence (an excerpt) gets the
    runner's excerpt rule; a repository the packet names is kept; everything
    else, paths included, the mixed rule on the whole string: a `/` never
    splits an opaque value into short runs. Only the fingerprints of
    findings the plane accepts (`_findings`) whose value is the one their
    fields hash to (`fingerprint_of`) are kept, wherever they are quoted:
    any other `sha256:`-prefixed run is masked like any opaque one. Other
    kinds pass through. The report is redacted again from the `raw` outcome
    under its own bound: the generic one would cut it at 8 KiB."""
    packet = _audit_packet(svc, workspace_id, job_id)
    if packet is None:
        return detail
    accepted, _ = _findings(packet, detail.get("findings"))
    keep = frozenset(
        f["fingerprint"].removeprefix("sha256:")
        for f in accepted
        if f["fingerprint"] == fingerprint_of(f)
    )
    listed = [*(packet.get("repos") or ()), packet.get("control_repo") or {}]
    repos = frozenset(str(r.get("full_name") or "").lower() for r in listed) - {""}
    out = _mask_deep(detail, keep)
    if isinstance(raw.get("report"), str):
        report = redact_text(raw["report"], max_len=REPORT_CHARS)
        out["report"] = _mask_opaque(report, keep)
    if isinstance(detail.get("findings"), list):
        out["findings"] = [
            _finding_masked(f, keep, repos) if isinstance(f, Mapping) else _mask_deep(f)
            for f in detail["findings"]
        ]
    return out


def _finding_masked(
    f: Mapping[str, Any], keep: frozenset[str], repos: frozenset[str]
) -> dict[str, Any]:
    out = _mask_deep(f, keep)
    if isinstance(f.get("repo"), str) and f["repo"].lower() in repos:
        out["repo"] = f["repo"]  # a repository of the packet, named by the plane
    if isinstance(f.get("evidence"), str):
        out["evidence"] = _EXCERPT_RE.sub(MARK, f["evidence"])
    return out


def _mask_deep(value: Any, keep: frozenset[str] = frozenset()) -> Any:
    if isinstance(value, str):
        return _mask_opaque(value, keep)
    if isinstance(value, Mapping):
        return {_mask_deep(k, keep): _mask_deep(v, keep) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_deep(v, keep) for v in value]
    return value


def mask_events(
    svc: Services, workspace_id: str, job_id: str, events: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The events of a `project_audit` attempt with every string of their
    detail, keys included, under the opaque rule before they are stored
    (SC-004): a log line can quote a repository file. No fingerprint is
    verified yet, so none is kept. The `service_info` member is the plane's
    allowlisted snapshot, validated and stripped later, and is kept as is;
    other kinds pass through."""
    if _audit_packet(svc, workspace_id, job_id) is None:
        return events
    out = []
    for event in events:
        detail = event.get("detail")
        if isinstance(detail, Mapping):
            info = {k: v for k, v in detail.items() if k == "service_info"}
            rest = {k: v for k, v in detail.items() if k != "service_info"}
            detail = {**_mask_deep(rest), **info}
        out.append({**event, "detail": detail})
    return out


def settle(conn: Any, plan: Any, job: Any, outcome: str, detail: Mapping[str, Any]):
    """(state, note) of a terminal report; plans the follow-up actions."""
    run = detail.get("run") if isinstance(detail.get("run"), Mapping) else {}
    if outcome != "succeeded" or not run.get("ok"):
        note = detail.get("note") or run.get("headline") or detail.get("error") or ""
        return "failed", str(note)[:4000]
    findings, dropped = _findings(job.packet, detail.get("findings"))
    counts = {s: sum(f["severity"] == s for f in findings) for s in SEVERITIES}
    note = " · ".join(f"{s} {n}" for s, n in counts.items())
    if dropped:
        note += f" · {dropped} dropped"
    control = job.packet.get("control_repo") or {}
    control_private = bool(control.get("private", True))
    repos_private = {
        str(r.get("full_name")): bool(r.get("private", True))
        for r in job.packet.get("repos") or ()
    }
    if not control_private and (counts["S1"] or counts["S2"]):
        note += " · S1/S2 withheld: control repository is public"
    report = _plan_report(conn, job, detail, control) if control_private else None
    reported = detail.get("dropped")
    reported = reported if isinstance(reported, int) and reported > 0 else 0
    filing = audit_actions.plan_actions(
        plan,
        job,
        findings,
        counts,
        control_private,
        repos_private,
        floor=str(job.packet.get("floor") or "S2"),
        # The runner's cut past 200 findings and the plane's re-check.
        dropped=dropped + reported,
        report_path=report,
    )
    if filing:
        # A group of their own, in order (the summary reads the filings);
        # a failed filing skips no other one nor the summary (`ISOLATED`).
        outbox.plan(
            conn,
            job.workspace_id,
            job.project_id,
            f"job:{job.id}:audit",
            filing,
            job_id=job.id,
        )
    return "succeeded", note


def _plan_report(
    conn: Any, job: Any, detail: Mapping[str, Any], control: Mapping[str, Any]
) -> str | None:
    """Plan the report's commit to the private control repository (S6.1) and
    return its path; None without a report. Its own group: a failed filing
    never skips the report, nor a failed report the filing."""
    report = detail.get("report")
    if not isinstance(report, str) or not report or not control.get("id"):
        return None
    project = conn.execute(
        "SELECT slug FROM projects WHERE workspace_id = %s AND id = %s",
        (job.workspace_id, job.project_id),
    ).fetchone()
    if project is None:
        return None
    today = dt.datetime.now(dt.UTC).date()
    path = audit_actions.report_path(str(project["slug"]), job.id, today)
    outbox.plan(
        conn,
        job.workspace_id,
        job.project_id,
        f"job:{job.id}:report",
        [
            outbox.Planned(
                kind=audit_actions.REPORT_KIND,
                dedup=f"audit-report:{job.id}",
                repo_id=int(control["id"]),
                # The stored report: credential-redacted and masked (`mask_report`).
                payload={
                    "path": path,
                    "content": report,
                    "message": audit_actions.report_message(today),
                },
            )
        ],
        job_id=job.id,
    )
    return path
