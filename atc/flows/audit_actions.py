"""The outbox actions a settled `project_audit` plans (control spec 035).

`audit.settle` calls `plan_actions` in the lease transaction with the
findings the plane accepted: one `audit_file` per finding at or above the
floor and one `audit_summary` per job (US5), executed as Autop ATC by
`file_finding` and `file_summary`; no card is added here (the board's
auto-add does it, spec 033 US7). The report commit (`audit_report`, US6) is
planned by `audit.settle` in a group of its own and executed by
`commit_report` as Autop Coder.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from atc.github import contents, issues
from atc.github.client import GitHubError, GitHubUnavailable
from atc.redact import redact_text
from atc.store import actions as outbox
from atc.store import intake

REPORT_KIND = "audit_report"
FILE_KIND = "audit_file"
SUMMARY_KIND = "audit_summary"
SEVERITIES = ("S1", "S2", "S3", "S4")
# (name, colour, description); only the labels an issue carries are ensured.
AUDIT_LABELS = {
    "autop": ("1d76db", "Worked by Autop / eligible for CI auto-fix"),
    "audit": ("5319e7", "Filed by an Autop project audit"),
    "security": ("b60205", "Security-relevant audit finding"),
    "needs-human": ("d93f0b", "Needs a person before Autop continues"),
    "P1": ("d93f0b", "Priority 1"),
    "P2": ("fbca04", "Priority 2"),
    "P3": ("0e8a16", "Priority 3"),
}
SENSITIVE_CATEGORIES = frozenset(
    {
        "secrets-and-credentials",
        "authentication-and-sessions",
        "data-exposure-and-logging",
    }
)
PRIORITY = {"S1": "P1", "S2": "P2", "S3": "P3", "S4": "P3"}
FINDING_MARK = "Audit-finding: "
RUN_MARK = "Audit-run: "
# GitHub's issue body limit is 65,536 characters.
MAX_BODY = 60_000
MAX_TITLE = 256
MAX_LISTED = 200
# The summary bounds each listed entry, never the list: every filing, every
# below-floor finding and every section stays (S5.5). The reserve covers the
# headings, the counts line, the report line and the mark.
SUMMARY_RESERVE = 4_000
MIN_ENTRY, MAX_ENTRY = 120, 1_000
WITHHELD_NOTE = "S1/S2 withheld: control repository is public"
# The settled report is already cut at the contract's 64 KiB (plus the
# truncation mark); this bound only limits the second redaction's regex work.
MAX_REPORT = 2 * 65_536


def report_path(project_slug: str, job_id: str, date: dt.date) -> str:
    """`audits/<YYYY-MM-DD>/<project slug>-<first 8 of the job id>.md`."""
    return f"audits/{date.isoformat()}/{project_slug}-{job_id[:8]}.md"


def report_message(date: dt.date) -> str:
    return f"audit: project audit report {date.isoformat()}"


def _rank(severity: str) -> int:
    return SEVERITIES.index(severity) if severity in SEVERITIES else len(SEVERITIES)


def target_for(
    finding: Mapping[str, Any],
    repos_private: Mapping[str, bool],
    control_private: bool,
    floor: str,
) -> str:
    """Where a finding goes: `own` (its repository), `control` (redirected
    from a public repository, S5.2), `withheld` (S1/S2 while the control
    repository is public, S5.3) or `below` (the floor, S5.5). A repository
    the project does not list is its own control repository here; unknown
    ones were dropped at settlement."""
    severity = str(finding.get("severity"))
    sensitive = severity in ("S1", "S2")
    if sensitive and not control_private:
        return "withheld"  # never named in a public repository, floor or not
    if _rank(severity) > _rank(floor):
        return "below"
    private = repos_private.get(str(finding.get("repo")), control_private)
    if sensitive and not private:
        return "control"
    return "own"


def title_for(finding: Mapping[str, Any], redirected: bool) -> str:
    """At most GitHub's 256 title characters (a longer one is refused)."""
    where = f" [{finding.get('repo')}]" if redirected else ""
    title = f"Audit {finding.get('severity')}{where}: {_line(finding.get('title'))}"
    return title if len(title) <= MAX_TITLE else title[: MAX_TITLE - 1] + "…"


def labels_for(finding: Mapping[str, Any]) -> list[str]:
    severity = str(finding.get("severity"))
    labels = ["autop", "audit", PRIORITY.get(severity, "P3")]
    if str(finding.get("category")) in SENSITIVE_CATEGORIES:
        labels.append("security")
    if severity == "S1":
        labels.append("needs-human")
    return labels


def plan_actions(
    plan: Any,
    job: Any,
    findings: list[dict[str, Any]],
    counts: Mapping[str, int],
    control_private: bool,
    repos_private: Mapping[str, bool],
    *,
    floor: str = "S2",
    dropped: int = 0,
    report_path: str | None = None,
) -> list[outbox.Planned]:
    """The actions for one audit's accepted findings, in order: one
    `audit_file` per finding at or above the floor that is not withheld,
    then the job's one `audit_summary` in the control repository (S5.1 to
    S5.3, S5.5, S5.6). `report_path` is the report's file when one is
    committed (the summary and the issues link it)."""
    control = job.packet.get("control_repo") or {}
    if not control.get("id"):
        return []
    ids = {str(r.get("full_name")): int(r["id"]) for r in job.packet.get("repos") or ()}
    ids[str(control.get("full_name"))] = int(control["id"])
    date = dt.datetime.now(dt.UTC).date().isoformat()
    planned: list[outbox.Planned] = []
    filed: list[dict[str, Any]] = []
    redirected: list[dict[str, Any]] = []
    below: list[dict[str, Any]] = []
    withheld: dict[str, dict[str, int]] = {}
    for f in findings:
        target = target_for(f, repos_private, control_private, floor)
        repo = str(f.get("repo"))
        if target == "withheld":
            per = withheld.setdefault(repo, {})
            per[f["severity"]] = per.get(f["severity"], 0) + 1
            continue
        if target == "below" or repo not in ids:
            below.append(
                {k: f.get(k) for k in ("severity", "repo", "path", "title", "rule")}
            )
            continue
        moved = target == "control"
        where = str(control.get("full_name")) if moved else repo
        entry = {
            "repo": where,
            "origin": repo,
            "severity": f["severity"],
            "fingerprint": f["fingerprint"],
            "title": title_for(f, moved),
        }
        (redirected if moved else filed).append(entry)
        planned.append(
            outbox.Planned(
                kind=FILE_KIND,
                dedup=f"audit-finding:{job.id}:{f['fingerprint']}",
                repo_id=ids[where],
                payload={
                    "repo": repo,
                    "finding": dict(f),
                    "floor": floor,
                    "redirected": moved,
                    "job_id": job.id,
                    "report_path": report_path,
                },
            )
        )
    planned.append(
        outbox.Planned(
            kind=SUMMARY_KIND,
            dedup=f"audit-summary:{job.id}",
            repo_id=int(control["id"]),
            payload={
                "job_id": job.id,
                "date": date,
                "floor": floor,
                "counts": {s: int(counts.get(s, 0)) for s in SEVERITIES},
                "below_floor": below[:MAX_LISTED],
                "filed": filed,
                "redirected": redirected,
                # Counts per repository only: no path, no title (S5.3).
                "withheld": withheld,
                "dropped": int(dropped),
                "report_path": report_path,
            },
        )
    )
    return planned


# ── bodies ───────────────────────────────────────────────────────────────────


def _line(value: Any) -> str:
    """One line of model text: no newline, no backtick, no mention."""
    text = " ".join(str(value or "").split())
    return text.replace("`", "'").replace("@", "@\u200b")


def _bare(text: str) -> str:
    """A model-written line standing alone in a body: never one of the
    marks the deduplication reads (`_marks`)."""
    if text.startswith((FINDING_MARK.strip(), RUN_MARK.strip())):
        return f"\u200b{text}"
    return text


def _first_sentence(text: str) -> str:
    text = _line(text)
    for i, c in enumerate(text):
        if c in ".!?" and (i + 1 == len(text) or text[i + 1] == " "):
            return text[: i + 1]
    return text


def _cut(text: str, n: int) -> str:
    return text if len(text) <= n else text[: max(n - 1, 0)] + "…"


def _job_url(origin: str, job_id: str) -> str:
    return f"{origin.rstrip('/')}/jobs/{job_id}"


def finding_body(
    finding: Mapping[str, Any],
    *,
    job_id: str,
    job_url: str,
    report_path: str | None,
    regression_of: tuple[str, str] | None = None,
) -> str:
    """The issue body of contracts/audit-packet.md §Issue bodies (S5.1);
    `regression_of` is the completed issue's reference (`#N`, or
    `owner/repo#N` in the other repository) and closing date."""
    f = finding
    line = f.get("line")
    at = f" line {int(line)}" if isinstance(line, int) else ""
    excerpt = [_line(x) for x in str(f.get("evidence") or "").splitlines()]
    recommendation = _line(f.get("recommendation"))
    lines = ["## Problem"]
    if regression_of is not None:
        ref, closed = regression_of
        on = f" on {closed}" if closed else ""
        lines += [f"Regression of {ref} (closed as completed{on}).", ""]
    lines += [
        f"{_line(f.get('category'))} · {_line(f.get('severity'))} · "
        f"confidence {_line(f.get('confidence'))} · rule `{_line(f.get('rule'))}`",
        "",
        f"Repository `{_line(f.get('repo'))}`, `{_line(f.get('path'))}`{at}:",
        "",
        *([f"> {x}" for x in excerpt if x] or ["> (no excerpt)"]),
        "",
        _bare(recommendation),
        "",
        "## Acceptance criteria",
        f"- [ ] {_first_sentence(recommendation) or 'The finding is addressed.'}",
        f"- [ ] The evidence at `{_line(f.get('path'))}` no longer shows this "
        "finding and the change is covered by the repository's gates.",
        "",
        "## Links",
        f"- Audit run: {job_url}",
    ]
    if report_path:
        lines.append(f"- Report: `{report_path}` in the control repository")
    marks = f"\n\n{FINDING_MARK}{f.get('fingerprint')}\n{RUN_MARK}{job_id}\n"
    # The marks after the bound: the deduplication reads them.
    return redact_text("\n".join(lines), max_len=MAX_BODY) + marks


def summary_body(payload: Mapping[str, Any]) -> str:
    """The summary issue body of contracts/audit-packet.md (S5.5). `filed`
    and `redirected` entries carry the issue `number` resolved at execution."""
    p = payload
    counts = p.get("counts") or {}
    head = " · ".join(f"{s} {int(counts.get(s, 0))}" for s in SEVERITIES)
    head += f" · floor {p.get('floor')} · {int(p.get('dropped') or 0)} findings dropped"
    lines = [
        f"## Audit of {_line(p.get('project'))} on {p.get('date')}",
        head,
        "",
    ]
    listed = sum(
        len(p.get(k) or ()) for k in ("filed", "redirected", "withheld", "below_floor")
    )
    cap = (MAX_BODY - SUMMARY_RESERVE) // max(listed, 1)
    cap = max(MIN_ENTRY, min(MAX_ENTRY, cap))

    def issue(entry: Mapping[str, Any]) -> str:
        number = entry.get("number")
        ref = f"{entry['repo']}#{number}" if number else f"{entry['repo']} (not filed)"
        return f"- {ref} — {_cut(_line(entry.get('title')), cap - len(ref) - 5)}"

    if p.get("filed"):
        lines += ["## Filed", *(issue(e) for e in p["filed"])]
    if p.get("redirected"):
        lines += [
            "## Filed in the control repository (public repository findings)",
            *(issue(e) for e in p["redirected"]),
        ]
    if p.get("withheld"):
        lines.append("## Withheld (the control repository is public; counts only)")
        for repo, per in sorted(p["withheld"].items()):
            # The contract's multiplication sign.
            times = "\u00d7"
            parts = ", ".join(f"{per[s]} {times} {s}" for s in SEVERITIES if per.get(s))
            lines.append(f"- {_line(repo)}: {parts}")
    if p.get("below_floor"):
        lines.append("## Below the floor")
        for f in p["below_floor"]:
            where = f"- {_line(f.get('severity'))} · {_line(f.get('repo'))} · "
            # The three model fields share what the entry's bound leaves.
            each = max(16, (cap - len(where) - 10) // 3)
            path, title, rule = (
                _cut(_line(f.get(k)), each) for k in ("path", "title", "rule")
            )
            lines.append(f"{where}`{path}` · {title} · `{rule}`")
    lines.append("## Report")
    report = f"`{p['report_path']}` · " if p.get("report_path") else ""
    lines.append(f"{report}job {p.get('job_url')}")
    marks = f"\n\n{RUN_MARK}{p.get('job_id')}\n"
    return redact_text("\n".join(lines), max_len=MAX_BODY) + marks


# ── execution (Autop ATC, under the outbox's claim) ──────────────────────────


def _marks(body: Any) -> set[str]:
    return {x.strip() for x in str(body or "").splitlines()}


def _audit_issues(gh: Any, token: str, repo: str) -> list[dict[str, Any]]:
    """Every issue of `repo`, open and closed, whoever opened it and whatever
    its labels: the body marks are the identity (FR-028), so a filing whose
    `audit` label a person removed, or an issue a person opened carrying a
    finding's line, is still found. Paged here: the client's `paginate_list`
    replaces a path's query with its own page parameters, which would read
    open issues only."""
    out: list[dict[str, Any]] = []
    page = 1
    while True:
        body = gh.request(
            "GET",
            f"/repos/{repo}/issues",
            what="GET /repos/{repo}/issues",
            bearer=token,
            params={"state": "all", "per_page": 100, "page": page},
        ).json()
        if not isinstance(body, list):
            raise GitHubError(200, "GET /repos/{repo}/issues (not a list)")
        for i in body:
            if isinstance(i, dict) and "pull_request" in i:
                continue
            # An entry without its `body` field could carry a mark unseen:
            # fail closed (a documented null body is an issue with no marks).
            if not isinstance(i, dict) or "body" not in i:
                raise GitHubError(200, "GET /repos/{repo}/issues (no body field)")
            out.append(i)
        if len(body) < 100:
            return out
        page += 1


def _standing(item: Mapping[str, Any]) -> str:
    """`open`, `not_planned` (or a duplicate), `completed`, or `unknown` when
    GitHub's answer lacks the state or the closing reason that would say."""
    state, reason = item.get("state"), item.get("state_reason")
    if state == "open":
        return "open"
    if state != "closed":
        return "unknown"
    if reason in ("not_planned", "duplicate"):
        return "not_planned"
    return "completed" if reason == "completed" else "unknown"


def _classify(items: list[dict[str, Any]], fingerprint: str):
    """(state, issue) of the issue that decides a finding's filing: an open
    one first, then one closed as not planned (or a duplicate), then one
    whose standing is unknown (fail closed: never taken for a completed
    predecessor), then the latest closed as completed; None when no issue
    carries the mark."""
    mark = f"{FINDING_MARK}{fingerprint}"
    found = [i for i in items if mark in _marks(i.get("body"))]
    for state in ("open", "not_planned", "unknown", "completed"):
        hits = [i for i in found if _standing(i) == state]
        if hits:
            return state, max(hits, key=lambda i: int(i.get("number") or 0))
    return None


def _this_run(items: list[dict[str, Any]], fingerprint: str, job_id: str):
    """The latest issue carrying both the fingerprint's and the run's marks,
    whatever its state: this job already filed it (a retry after an
    ambiguous answer), so it is never filed again nor taken for a regression."""
    want = {f"{FINDING_MARK}{fingerprint}", f"{RUN_MARK}{job_id}"}
    hits = [i for i in items if want <= _marks(i.get("body"))]
    return max(hits, key=lambda i: int(i.get("number") or 0)) if hits else None


def _run_summary(items: list[dict[str, Any]], job_id: str):
    """The issue carrying the run's `Audit-run:` line and no finding line:
    the job's summary, or None."""
    run = f"{RUN_MARK}{job_id}"
    for item in items:
        marks = _marks(item.get("body"))
        if run in marks and not any(m.startswith(FINDING_MARK) for m in marks):
            return item
    return None


def _created_number(
    gh: Any, token: str, repo: str, created: Mapping[str, Any], find: Any
) -> int:
    """The number of the issue just created: the answer's, or, when the
    answer lacks it, the one `find` reads back from `repo`; neither yet is
    ambiguous, retried (the retry's lookup finds it) and never recorded
    as a success without its issue (FR-029)."""
    number = created.get("number")
    if number is None:
        item = find(_audit_issues(gh, token, repo))
        if item is None:
            raise GitHubUnavailable(201, "POST /repos/{repo}/issues (no number)")
        number = item["number"]
    return int(number)


def existing(gh: Any, token: str, repo: str, fingerprint: str):
    """`("open" | "not_planned" | "unknown" | "completed", number)` of the
    issue in `repo` carrying the fingerprint's `Audit-finding:` line, or None."""
    hit = _classify(_audit_issues(gh, token, repo), fingerprint)
    return (hit[0], int(hit[1]["number"])) if hit else None


@contextmanager
def _xact_lock(ctx: Any, *keys: str) -> Iterator[None]:
    with ctx.svc.database().transaction() as conn:
        for key in sorted(set(keys)):  # one order: no two holders deadlock
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,)
            )
        yield


def _filing_lock(ctx: Any, repo_ids: list[int], fingerprint: str):
    """One advisory lock per repository the finding may be filed in and its
    fingerprint, held from the lookup to the creation: two jobs' filings of
    one finding (separate groups and dedup keys) never both find no issue
    and both create one (FR-028), nor does a retry miss its own filing in
    the other repository while it is created there."""
    return _xact_lock(ctx, *(f"audit-file:{int(r)}:{fingerprint}" for r in repo_ids))


def _summary_lock(ctx: Any, job_id: str):
    """One advisory lock per job, held from the summary's lookup to its
    creation: an executor whose claim lapsed while its create is in flight
    still holds it, so the replacement finds that summary (FR-029)."""
    return _xact_lock(ctx, f"audit-summary:{job_id}")


def _ensure(ctx: Any, repo: str, labels: list[str]) -> None:
    for name in labels:
        color, description = AUDIT_LABELS[name]
        issues.ensure_label(
            ctx.svc.github, ctx.token_for_repo(repo), repo, name, color, description
        )


def _control_name(ctx: Any) -> str:
    from atc.actions import _Skip

    with ctx.svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT full_name FROM github_repos WHERE id = %s AND account_id = %s",
            (ctx.control_repo_id, ctx.account_id),
        ).fetchone()
    if row is None:
        raise _Skip("the control repository is no longer known")
    return str(row["full_name"])


def _known_repo(ctx: Any, name: str) -> tuple[str, int] | None:
    """(full name, id) of an organisation repository the plane knows."""
    with ctx.svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT id, full_name FROM github_repos "
            "WHERE full_name = %s AND account_id = %s",
            (name, ctx.account_id),
        ).fetchone()
    return (str(row["full_name"]), int(row["id"])) if row else None


def _note_withheld(ctx: Any, a: outbox.Action) -> None:
    """The job note says S1/S2 were withheld (S5.3) when the control
    repository turned public after settlement; once."""
    with ctx.svc.database().transaction() as conn:
        conn.execute(
            "UPDATE jobs SET note = CASE WHEN COALESCE(note, '') = '' THEN %s "
            "ELSE note || ' · ' || %s END "
            "WHERE workspace_id = %s AND id = %s "
            "AND position(%s in COALESCE(note, '')) = 0",
            (
                WITHHELD_NOTE,
                WITHHELD_NOTE,
                a.workspace_id,
                str(a.payload["job_id"]),
                WITHHELD_NOTE,
            ),
        )


def file_finding(ctx: Any, a: outbox.Action) -> dict[str, Any]:
    """File one finding (S5.1 to S5.4): ensure its labels, skip an issue this
    run already filed, skip an open or not-planned issue carrying its
    fingerprint, name a completed one as the regression's predecessor (one
    whose state or reason is missing files nothing), and create the issue in
    `ctx.repo` (the finding's repository, or the control repository when
    redirected); an S1/S2 finding's issues are looked for in both. The
    lookup and the creation hold `_filing_lock`."""
    from atc.actions import _Skip  # the executor imports this module lazily

    p = a.payload
    finding = dict(p["finding"])
    fingerprint = str(finding["fingerprint"])
    redirected = bool(p.get("redirected"))
    if redirected and a.repo_id != ctx.control_repo_id:
        raise _Skip("a redirected finding is filed in the control repository only")
    gh, token = ctx.svc.github, ctx.token
    target = ctx.repo
    # Every repository it may have been filed in: a retry after an ambiguous
    # answer or a lapsed claim, the visibility changed meanwhile, finds its
    # own filing in the other one (FR-030), and a later run an earlier run's
    # issue there, open, not planned or completed (FR-028).
    candidates = {ctx.repo: a.repo_id}
    # The packet's visibility is the one at queueing; GitHub's answer now
    # decides an S1/S2 finding (S5.2, S5.3): withheld while the control
    # repository is public, redirected there from a repository made public.
    if finding.get("severity") in ("S1", "S2"):
        control = _control_name(ctx)
        candidates[control] = ctx.control_repo_id
        source = _known_repo(ctx, str(finding.get("repo")))
        if source is not None:  # a finding redirected when planned
            candidates.setdefault(*source)
        control_private, _branch = contents.live_repo(
            gh, ctx.token_for_repo(control), control
        )
        if not control_private:
            _note_withheld(ctx, a)
            raise _Skip("the control repository is public now: S1/S2 are withheld")
        if not redirected:
            private, _branch = contents.live_repo(gh, token, target)
            if not private:
                target, redirected = control, True
    labels = labels_for(finding)
    _ensure(ctx, target, labels)
    with _filing_lock(ctx, list(candidates.values()), fingerprint):
        others = [r for r in candidates if r != target]
        return _file_once(ctx, p, finding, target, redirected, labels, others)


def _file_once(
    ctx: Any,
    p: Mapping[str, Any],
    finding: dict[str, Any],
    target: str,
    redirected: bool,
    labels: list[str],
    others: list[str],
) -> dict[str, Any]:
    """The lookup and the creation of `file_finding`, under its lock; this
    run's own filing, and any run's issue that decides the filing, are
    looked for in `others` too (the target's wins a tie)."""
    from atc.actions import _Skip

    gh, token = ctx.svc.github, ctx.token_for_repo(target)
    job_id = str(p["job_id"])
    fingerprint = str(finding["fingerprint"])
    seen = {
        repo: _audit_issues(gh, ctx.token_for_repo(repo), repo)
        for repo in (target, *others)
    }
    for repo, found in seen.items():
        mine = _this_run(found, fingerprint, job_id)
        if mine is not None:
            number = int(mine["number"])
            return {"issue": number, "repo": repo, "note": f"already filed #{number}"}
    order = ("open", "not_planned", "unknown", "completed")
    hits = [(r, h) for r, found in seen.items() if (h := _classify(found, fingerprint))]
    regression = None
    if hits:
        repo, (state, item) = min(hits, key=lambda rh: order.index(rh[1][0]))
        number = int(item["number"])
        if state == "open":
            return {"issue": number, "repo": repo, "note": f"already filed #{number}"}
        if state == "not_planned":
            return {"issue": number, "repo": repo, "note": f"not planned #{number}"}
        if state == "unknown":
            raise _Skip(
                f"{repo}#{number} carries the finding with no known state or reason"
            )
        ref = f"#{number}" if repo == target else f"{repo}#{number}"
        regression = (ref, str(item.get("closed_at") or "")[:10])
    body = finding_body(
        finding,
        job_id=job_id,
        job_url=_job_url(ctx.svc.settings.web_origin, job_id),
        report_path=p.get("report_path"),
        regression_of=regression,
    )
    created = issues.create_issue(
        gh,
        token,
        target,
        title=redact_text(title_for(finding, redirected)),
        body=body,
        labels=labels,
    )
    number = _created_number(
        gh, token, target, created, lambda i: _this_run(i, fingerprint, job_id)
    )
    # The target is recorded: the summary names the issue where it is.
    if regression is not None:
        return {
            "issue": number,
            "repo": target,
            "note": f"regression of {regression[0]}",
        }
    if target != ctx.repo:
        note = f"filed #{number} in the control repository"
        return {"issue": number, "repo": target, "note": note}
    return {"issue": number, "repo": target, "note": f"filed #{number}"}


def _withhold(p: dict[str, Any]) -> dict[str, Any]:
    """The summary payload with every S1/S2 entry turned into a count per
    repository (S5.3): the control repository is public now."""
    withheld = {r: dict(per) for r, per in (p.get("withheld") or {}).items()}

    def keep(entry: Mapping[str, Any], repo_key: str) -> bool:
        severity = str(entry.get("severity"))
        if severity not in ("S1", "S2"):
            return True
        per = withheld.setdefault(str(entry.get(repo_key) or entry.get("repo")), {})
        per[severity] = per.get(severity, 0) + 1
        return False

    for key in ("filed", "redirected"):
        p[key] = [e for e in p.get(key) or () if keep(e, "origin")]
    p["below_floor"] = [e for e in p.get("below_floor") or () if keep(e, "repo")]
    p["withheld"] = withheld
    return p


def _recorded(ctx: Any, a: outbox.Action, job_id: str) -> list[dict[str, Any]]:
    """The job's `audit_file` and `audit_report` rows: what each filing and
    the report's commit actually did (state, result)."""
    with ctx.svc.database().transaction() as conn:
        rows = conn.execute(
            "SELECT kind, state, payload, result FROM plane_actions "
            "WHERE workspace_id = %s AND project_id = %s AND job_id = %s "
            "AND kind = ANY(%s)",
            (a.workspace_id, a.project_id, job_id, [FILE_KIND, REPORT_KIND]),
        ).fetchall()
    return [dict(r) for r in rows]


def file_summary(ctx: Any, a: outbox.Action) -> dict[str, Any]:
    """File the job's one summary issue in the control repository, labelled
    `audit` only (S5.5): an issue already carrying the job's `Audit-run:`
    line and no finding line is the summary, left as it is, and found before
    any write (the label is ensured only for a creation). The filed issues
    are the ones each `audit_file` recorded (its target repository, which a
    finding redirected at execution changed, and its issue number); the
    report's path is named only once its `audit_report` committed it, and
    the summary waits while that row is still pending or retrying. The
    lookup and the creation hold `_summary_lock`."""
    from atc.actions import _Defer, _Skip

    if a.repo_id != ctx.control_repo_id:
        raise _Skip("the summary is filed in the project's control repository only")
    p = dict(a.payload)
    gh, token = ctx.svc.github, ctx.token
    # Re-executed after its summary was filed: answered before anything is
    # written (no label ensured, no job note), as under the lock below.
    item = _run_summary(_audit_issues(gh, token, ctx.repo), str(p["job_id"]))
    if item is not None:
        number = int(item["number"])
        return {"issue": number, "note": f"already filed #{number}"}
    rows = _recorded(ctx, a, str(p["job_id"]))
    report = next((r for r in rows if r["kind"] == REPORT_KIND), None)
    if report is not None and report["state"] in ("pending", "running"):
        raise _Defer("waiting for the audit report's commit")
    committed = report is not None and report["state"] == "done"
    p["report_path"] = (report["result"].get("path") if committed else None) or None
    named = [*(p.get("filed") or ()), *(p.get("redirected") or ())]
    sensitive = any(
        e.get("severity") in ("S1", "S2")
        for e in [*named, *(p.get("below_floor") or ())]
    )
    if sensitive:  # planned for a private control repository: still so?
        private, _branch = contents.live_repo(gh, token, ctx.repo)
        if not private:
            p = _withhold(p)
            _note_withheld(ctx, a)
    filings = {
        str(r["payload"]["finding"]["fingerprint"]): r
        for r in rows
        if r["kind"] == FILE_KIND
    }

    def resolve(entry: Mapping[str, Any]) -> tuple[str, int | None]:
        row = filings.get(str(entry["fingerprint"]))
        done = row is not None and row["state"] == "done"
        number = row["result"].get("issue") if done else None
        if number is None:  # skipped or failed: not filed
            return str(entry["repo"]), None
        return str(row["result"].get("repo") or entry["repo"]), int(number)

    filed: list[dict[str, Any]] = []
    redirected: list[dict[str, Any]] = []
    for entry in p.get("filed") or ():
        repo, number = resolve(entry)
        if repo != entry["repo"]:  # redirected at execution
            finding = filings[str(entry["fingerprint"])]["payload"]["finding"]
            title = title_for(finding, True)
            redirected.append({**entry, "repo": repo, "number": number, "title": title})
        else:
            filed.append({**entry, "number": number})
    for entry in p.get("redirected") or ():
        repo, number = resolve(entry)
        # An earlier run's issue in the finding's own repository.
        if number is not None and repo == entry.get("origin"):
            finding = filings[str(entry["fingerprint"])]["payload"]["finding"]
            title = title_for(finding, False)
            filed.append({**entry, "repo": repo, "number": number, "title": title})
        else:
            redirected.append({**entry, "repo": repo, "number": number})
    p["filed"], p["redirected"] = filed, redirected
    with ctx.svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT name FROM projects WHERE workspace_id = %s AND id = %s",
            (a.workspace_id, a.project_id),
        ).fetchone()
    p["project"] = row["name"] if row else ctx.project_slug
    p["job_url"] = _job_url(ctx.svc.settings.web_origin, str(p["job_id"]))
    job_id = str(p["job_id"])
    with _summary_lock(ctx, job_id):
        item = _run_summary(_audit_issues(gh, token, ctx.repo), job_id)
        if item is not None:
            number = int(item["number"])
            return {"issue": number, "note": f"already filed #{number}"}
        _ensure(ctx, ctx.repo, ["audit"])
        created = issues.create_issue(
            gh,
            token,
            ctx.repo,
            title=f"Audit summary {p.get('date')}",
            body=summary_body(p),
            labels=["audit"],
        )
        number = _created_number(
            gh, token, ctx.repo, created, lambda i: _run_summary(i, job_id)
        )
    return {"issue": number, "note": f"filed #{number}"}


def commit_report(ctx: Any, a: outbox.Action) -> dict[str, Any]:
    """Write the redacted report to the control repository's default branch
    as Autop Coder (S6.1 to S6.4). The control repository must still be private
    and the organisation's Coder installation active (read live: either may
    have changed since settlement); the token is minted fresh for this one
    write, narrowed to the repository and `contents: write`, and never
    cached, stored or logged."""
    from atc.actions import _Skip  # the executor imports this module lazily

    if a.repo_id != ctx.control_repo_id:
        raise _Skip("the report is committed to the project's control repository only")
    with ctx.svc.database().transaction() as conn:
        repo = conn.execute(
            "SELECT private FROM github_repos WHERE id = %s",
            (a.repo_id,),
        ).fetchone()
        inst = intake.live_installation(conn, "coder", ctx.account_id)
        covering = intake.covering_installation(conn, "coder", a.repo_id)
    if repo is None:
        raise _Skip("the control repository is no longer known")
    if not repo["private"]:
        raise _Skip("the control repository is public")
    if inst is None or inst.status != "active":
        raise _Skip("Autop Coder is not installed on the organisation")
    if covering is None:  # a selection that leaves the control repository out
        raise _Skip("Autop Coder is not installed on the control repository")
    token = (
        ctx.svc.apps["coder"]
        .installation_token(
            covering,
            repository_ids=[a.repo_id],
            permissions={"contents": "write"},
            fresh=True,
        )
        .token
    )
    # The cached `github_repos` row lags a repository made public or given
    # another default branch (no event updates either): GitHub's own answer
    # decides before anything is written, and names the branch written to.
    private, branch = contents.live_repo(ctx.svc.github, token, ctx.repo)
    if not private:
        raise _Skip("the control repository is public")
    path = str(a.payload["path"])
    written = contents.put_file(
        ctx.svc.github,
        token,
        ctx.repo,
        path,
        redact_text(str(a.payload["content"]), max_len=MAX_REPORT),
        str(a.payload["message"]),
        branch,
    )
    return {"path": path, **written}
