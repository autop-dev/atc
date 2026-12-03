"""Runner load samples (control spec 028 US8, protocol 21; plan.md shared
contract B).

A runner (`source = 'runner'`) and its host helper (`'host'`) post what they
can see about the machine every 30 s: load, memory, disks, and from the
helper Docker usage and the last hygiene pass. A sample is labels and numbers
only (`validate`; anything else is `Rejected`, 422) and is kept 24 hours
(`atc.store.retention`). Every query names the workspace; the runner ids come
from the caller's runner credential or its workspace's runner list.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
from collections.abc import Iterable
from typing import Any

from psycopg.types.json import Jsonb

from atc.db import Rejected
from atc.redact import redact_text

MAX_BYTES = 4096
MAX_DISKS = 8
MAX_DOCKER = 4
MAX_KEPT = 20
SERIES_MAX = 480
SOURCES = ("runner", "host")
_LABEL = re.compile(r"[a-z_]{1,16}")


def _number(value: Any, *, integer: bool = True) -> bool:
    kinds = int if integer else (int, float)
    if isinstance(value, bool) or not isinstance(value, kinds):
        return False
    return value >= 0 and (isinstance(value, int) or math.isfinite(value))


def _counts(value: Any, keys: tuple[str, ...]) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == set(keys)
        and all(_number(value[k]) for k in keys)
    )


def _labelled(value: Any, keys: tuple[str, ...], most: int) -> bool:
    return (
        isinstance(value, dict)
        and len(value) <= most
        and all(_LABEL.fullmatch(k) and _counts(v, keys) for k, v in value.items())
    )


def _at(value: Any) -> bool:
    if not isinstance(value, str) or len(value) > 40:
        return False
    try:
        dt.datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _hygiene(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    kept = value.get("kept")
    return (
        set(value) == {"at", "removed", "freed", "kept"}
        and _at(value["at"])
        and _number(value["removed"])
        and _number(value["freed"])
        and isinstance(kept, list)
        and len(kept) <= MAX_KEPT
        and all(isinstance(k, str) and len(k) <= 60 for k in kept)
    )


def validate(sample: Any) -> dict[str, Any]:
    """The sample as stored, or `Rejected` naming the broken rule."""
    if not isinstance(sample, dict):
        raise Rejected("a load sample is an object")
    if len(json.dumps(sample, separators=(",", ":")).encode()) > MAX_BYTES:
        raise Rejected(f"a load sample is at most {MAX_BYTES} bytes")
    if not set(sample) <= {"at", "cpu", "mem", "disk", "docker", "hygiene"}:
        raise Rejected("a load sample has an unknown key")
    cpu, mem = sample.get("cpu"), sample.get("mem")
    if not (
        isinstance(cpu, dict)
        and set(cpu) == {"load1", "cores"}
        and _number(cpu["load1"], integer=False)
        and _number(cpu["cores"])
        and 1 <= cpu["cores"] <= 1024
    ):
        raise Rejected("cpu is {load1 >= 0, cores 1..1024}")
    if mem is not None and not _counts(mem, ("total", "available")):
        raise Rejected("mem is null or {total, available} non-negative integers")
    if not _labelled(sample.get("disk"), ("total", "free"), MAX_DISKS):
        raise Rejected(f"disk maps at most {MAX_DISKS} labels to {{total, free}}")
    docker = sample.get("docker")
    if docker is not None and not _labelled(
        docker, ("size", "reclaimable"), MAX_DOCKER
    ):
        raise Rejected(f"docker is null or at most {MAX_DOCKER} labelled sizes")
    hygiene = sample.get("hygiene")
    if hygiene is not None and not _hygiene(hygiene):
        raise Rejected("hygiene is null or {at, removed, freed, kept}")
    if "at" in sample and not _at(sample["at"]):
        raise Rejected("at is an ISO time")
    if hygiene is not None:
        hygiene = hygiene | {"kept": [redact_text(k) for k in hygiene["kept"]]}
        return sample | {"hygiene": hygiene}
    return dict(sample)


def record(
    conn: Any, workspace_id: str, runner_id: str, source: str, sample: dict
) -> None:
    conn.execute(
        "INSERT INTO runner_load_samples (workspace_id, runner_id, source, sample) "
        "VALUES (%s, %s, %s, %s)",
        (workspace_id, runner_id, source, Jsonb(sample)),
    )


def _view(row: dict[str, Any]) -> dict[str, Any]:
    """The stored sample, `at` being the plane's receive time."""
    return row["sample"] | {"at": row["sampled_at"].isoformat()}


def latest(
    conn: Any, workspace_id: str, runner_ids: Iterable[str]
) -> dict[str, dict[str, dict | None]]:
    """The newest sample per runner and source, in one query for the list
    (one index probe per pair rather than a scan of a day's samples)."""
    ids = list(runner_ids)
    out: dict[str, dict[str, dict | None]] = {r: dict.fromkeys(SOURCES) for r in ids}
    rows = conn.execute(
        "SELECT r.id::text AS runner_id, s.source, x.sampled_at, x.sample "
        "FROM unnest(%s::uuid[]) AS r(id) CROSS JOIN unnest(%s::text[]) AS s(source) "
        "CROSS JOIN LATERAL (SELECT sampled_at, sample FROM runner_load_samples "
        "WHERE workspace_id = %s AND runner_id = r.id AND source = s.source "
        "ORDER BY sampled_at DESC, id DESC LIMIT 1) AS x",
        (ids, list(SOURCES), workspace_id),
    ).fetchall()
    for row in rows:
        out[row["runner_id"]][row["source"]] = _view(row)
    return out


def series(
    conn: Any, workspace_id: str, runner_id: str, hours: int
) -> list[dict[str, Any]]:
    """The last `hours` of samples, oldest first: the newest `SERIES_MAX`."""
    rows = conn.execute(
        "SELECT * FROM (SELECT id, source, sampled_at, sample "
        "FROM runner_load_samples WHERE workspace_id = %s AND runner_id = %s "
        "AND sampled_at >= CURRENT_TIMESTAMP - (%s * INTERVAL '1 hour') "
        "ORDER BY sampled_at DESC, id DESC LIMIT %s) AS w ORDER BY sampled_at, id",
        (workspace_id, runner_id, hours, SERIES_MAX),
    ).fetchall()
    return [{"source": row["source"]} | _view(row) for row in rows]


def active_jobs(
    conn: Any, workspace_id: str, runner_ids: Iterable[str]
) -> dict[str, int]:
    """The live leases each runner holds (0 when none; an expired one the
    sweeper has not settled yet is no longer held)."""
    ids = list(runner_ids)
    rows = conn.execute(
        "SELECT runner_id, count(*) AS n FROM leases WHERE workspace_id = %s "
        "AND runner_id = ANY(%s) AND expires_at > CURRENT_TIMESTAMP "
        "GROUP BY runner_id",
        (workspace_id, ids),
    ).fetchall()
    return dict.fromkeys(ids, 0) | {row["runner_id"]: row["n"] for row in rows}
