"""Inspect, grant, or revoke one registered identity's workspace Viewer access."""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from collections.abc import Sequence
from typing import Any

from atc.db import Database, Rejected, StateStoreError
from atc.store.identity import IdentityStore
from atc.store.workspace_access import WorkspaceAccessStore

MAX_GITHUB_USER_ID = 2**63 - 1


class SafeArgumentParser(argparse.ArgumentParser):
    """Reject invalid input without echoing a supplied credential-like value."""

    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: invalid arguments\n")


def _positive_id(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive numeric id") from None
    if not 1 <= number <= MAX_GITHUB_USER_ID:
        raise argparse.ArgumentTypeError("must be a positive numeric id")
    return number


def _workspace_id(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError):
        raise argparse.ArgumentTypeError("must be a UUID") from None


def _bounded_text(name: str, maximum: int):
    def parse(value: str) -> str:
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise argparse.ArgumentTypeError(f"{name} contains a control character")
        cleaned = value.strip()
        if not 1 <= len(cleaned) <= maximum:
            raise argparse.ArgumentTypeError(f"{name} must be 1-{maximum} characters")
        return cleaned

    return parse


def parser() -> argparse.ArgumentParser:
    result = SafeArgumentParser(
        description="Manage one existing workspace Viewer registration.",
        epilog=(
            "Prerequisites: obtain workspace owner approval, verify both numeric "
            "GitHub ids, admit the target through the alpha signup allowlist, and "
            "have the target complete a separate GitHub sign-in before granting. "
            "ATC_DATABASE_URL is supplied only by the deployment environment."
        ),
    )
    commands = result.add_subparsers(dest="command", required=True)
    for name in ("inspect", "grant", "revoke"):
        command = commands.add_parser(name)
        command.add_argument("--workspace-id", required=True, type=_workspace_id)
        command.add_argument(
            "--github-user-id", required=True, type=_positive_id, dest="target_id"
        )
        command.add_argument(
            "--owner-github-user-id",
            required=True,
            type=_positive_id,
            dest="owner_id",
        )
        if name != "inspect":
            command.add_argument(
                "--operator", required=True, type=_bounded_text("operator", 100)
            )
            command.add_argument(
                "--reason", required=True, type=_bounded_text("reason", 500)
            )
    return result


def _resolve(identity: IdentityStore, args: argparse.Namespace):
    target = identity.tenant_by_github_user(args.target_id)
    if target is None:
        raise Rejected("target identity is not registered")
    owner = identity.tenant_by_github_user(args.owner_id)
    if owner is None:
        raise Rejected("workspace owner confirmation does not match")
    if owner.id == target.id:
        raise Rejected("a workspace owner cannot be its Viewer")
    workspace = identity.workspace_for_tenant(owner.id, args.workspace_id)
    if workspace is None:
        raise Rejected("workspace owner confirmation does not match")
    return target, workspace


def _output(*, target: Any, workspace: Any, state: str, result: str) -> dict[str, Any]:
    return {
        "workspace_id": workspace.id,
        "workspace_name": workspace.name,
        "target_login": target.login,
        "target_github_user_id": target.github_user_id,
        "state": state,
        "result": result,
    }


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    db: Database | None = None
    try:
        db = Database(os.environ.get("ATC_DATABASE_URL", ""))
        identity = IdentityStore(db)
        access = WorkspaceAccessStore(db)
        target, workspace = _resolve(identity, args)

        if args.command == "inspect":
            state = "viewer" if access.workspace(target.id, workspace.id) else "absent"
            output = _output(
                target=target, workspace=workspace, state=state, result="read-only"
            )
        else:
            change = getattr(access, f"{args.command}_viewer")
            changed = change(
                workspace.id,
                target.id,
                owner_github_user_id=args.owner_id,
                operator=args.operator,
                reason=args.reason,
            )
            output = _output(
                target=target,
                workspace=workspace,
                state="viewer" if args.command == "grant" else "absent",
                result="changed" if changed else "unchanged",
            )
        print(json.dumps(output, sort_keys=True))
        return 0
    except StateStoreError as exc:
        print(f"workspace_access: {exc}", file=sys.stderr)
        return 2
    finally:
        if db is not None:
            db.close()


if __name__ == "__main__":
    sys.exit(main())
