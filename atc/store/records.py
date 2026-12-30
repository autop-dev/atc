"""Typed rows returned by the store (the core's state_store.py dataclasses, plus
the tenancy entities). Frozen so a caller cannot mutate what it did not write."""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import Any, Literal

APPS: tuple[str, ...] = ("atc", "coder", "reviewer")
PROTECTED_ADMIN_GITHUB_USER_ID = 14872445


@dataclasses.dataclass(frozen=True)
class Tenant:
    id: str
    github_user_id: int
    login: str
    name: str | None
    avatar_url: str | None
    access_level: Literal["pending", "member", "admin"]


@dataclasses.dataclass(frozen=True)
class Workspace:
    id: str
    tenant_id: str
    name: str
    is_default: bool


@dataclasses.dataclass(frozen=True)
class MemberProject:
    project_id: str
    account_id: int


@dataclasses.dataclass(frozen=True)
class WorkspaceAccess:
    """One workspace as visible to a particular registered identity."""

    workspace: Workspace
    role: Literal["owner", "member", "viewer"]
    owner_login: str
    projects: tuple[MemberProject, ...] = ()


@dataclasses.dataclass(frozen=True)
class Installation:
    installation_id: int
    app: str
    account_id: int
    account_login: str
    account_type: str
    repository_selection: str
    status: str
    status_reason: str | None
    permissions: dict[str, str] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class Org:
    """A GitHub organisation linked to a workspace, with per-App installation."""

    account_id: int
    login: str
    role: str
    verified_at: dt.datetime
    installations: dict[str, Installation | None]


@dataclasses.dataclass(frozen=True)
class Repo:
    id: int
    account_id: int
    full_name: str
    private: bool
    archived: bool
    coverage: dict[str, bool]

    @property
    def covered(self) -> bool:
        return all(self.coverage.get(app, False) for app in APPS)


@dataclasses.dataclass(frozen=True)
class Project:
    id: str
    workspace_id: str
    account_id: int
    org_login: str
    name: str
    slug: str
    status: str
    paused_reason: str | None
    board_number: int
    board_node_id: str
    control_repo_id: int
    repo_ids: tuple[int, ...]
    config: dict[str, Any]
    config_version: int
    created_at: dt.datetime
    updated_at: dt.datetime


@dataclasses.dataclass(frozen=True)
class JobRecord:
    id: str
    idempotency_key: str
    project_id: str
    kind: str
    target: str
    priority: str
    state: str
    packet: dict[str, Any]
    repo_id: int | None = None
    runtime: str | None = None
    # Safe default: unknown work is treated as able to mutate GitHub, so an
    # expired lease reconciles instead of retrying (D4).
    mutating: bool = True
    max_attempts: int = 3
    cancel_requested: bool = False
    # The core's one-line finish note (`jobs.finish(key, state, note)`).
    note: str | None = None
    created_at: dt.datetime = dataclasses.field(
        default_factory=lambda: dt.datetime.now(dt.UTC)
    )
    updated_at: dt.datetime = dataclasses.field(
        default_factory=lambda: dt.datetime.now(dt.UTC)
    )
    # When the job reached a terminal state; None while it has not.
    finished_at: dt.datetime | None = None


@dataclasses.dataclass(frozen=True)
class SoloOffer:
    git_dir: str | None
    git_identity: dict[str, str]


@dataclasses.dataclass(frozen=True)
class Claim:
    attempt_id: str
    job_id: str
    runner_id: str
    ordinal: int
    epoch: int
    expires_at: dt.datetime
    # The capability re-read inside the lease transaction. Packet assembly
    # must use this instead of the endpoint's pre-long-poll observation.
    runner_runtimes: tuple[str, ...] = ()
    solo_offer: SoloOffer | None = None


@dataclasses.dataclass(frozen=True)
class Event:
    attempt_id: str
    sequence: int
    kind: str
    detail: dict[str, Any]
    occurred_at: dt.datetime
