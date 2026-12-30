"""Set up a Solo plane from the operator's machine."""

import argparse
import re
import sys
from functools import partial
from pathlib import Path

import psycopg

from atc import projectconfig
from atc.api.runner_v1 import ENROLLMENT_PREFIX
from atc.auth.sessions import new_token, token_hash
from atc.db import Conflict, Rejected, StateStoreError
from atc.db.migrate import migrate
from atc.flows import prepare
from atc.github.client import GitHubError
from atc.projectconfig import identity
from atc.projectconfig.schema import RUNNER_RUNTIMES, as_dict
from atc.services import Services
from atc.settings import BoundaryViolation, SettingError, Settings
from atc.solo import bootstrap, gitread, repos
from atc.store import WorkspaceStore, coverage
from atc.store.runners import RunnerStore


def _repository(value, *, control=False):
    name, _, directory = value.partition("=")
    if control:
        directory = value
    elif not directory:
        raise argparse.ArgumentTypeError("expected NAME=GIT_DIR")
    path = Path(directory)
    if not path.is_absolute():
        raise argparse.ArgumentTypeError("git directory must be absolute")
    try:
        path = path.resolve(strict=True)
        if control:
            name = (path.parent if path.name == ".git" else path).name.removesuffix(
                ".git"
            )
        repos.validate_name(name)
        ref = gitread.run(str(path), "symbolic-ref", "HEAD", cap=4096).decode()
    except (GitHubError, OSError, ValueError) as exc:
        raise argparse.ArgumentTypeError(
            "expected an existing git directory with a local default branch"
        ) from exc
    except Rejected as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    branch = re.fullmatch(r"refs/heads/(.+)\n", ref)
    if not branch:
        raise argparse.ArgumentTypeError(
            "git directory must have a local default branch"
        )
    return name, str(path), branch[1]


def _flow(value):
    runtime, sep, model = value.partition(":")
    valid_model = not sep or (model.strip() and model.isprintable())
    if runtime not in RUNNER_RUNTIMES or not valid_model:
        raise argparse.ArgumentTypeError("expected a supported RUNTIME[:MODEL]")
    return {"runtime": runtime, **({"model": model} if sep else {})}


def _project(value):
    name = value.strip()
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not slug or len(slug) > 63 or len(name) > 100 or not name.isprintable():
        raise argparse.ArgumentTypeError("expected a name with a 1-63 character slug")
    return name, slug


def _config(args, current):
    config = {**current, "git_identity": args.git_identity}
    flags = []
    if args.pre_review or args.review:
        agents = as_dict(config.get("agents"))
        flows = as_dict(agents.get("flows")).copy()
        if args.pre_review:
            flows["pre_review"] = args.pre_review
            flags.append("--pre-review")
        if args.review:
            flows["pr_review"] = args.review
            flags.append("--review")
        config["agents"] = {**agents, "flows": flows}
    try:
        return projectconfig.validate(config, org_login="local")
    except Rejected as exc:
        if not flags:
            raise
        raise Rejected(f"{' / '.join(flags)}: {exc}") from exc


def _validate(args):
    runner_pattern = r"[a-z0-9][a-z0-9-]{0,62}"
    if args.runner is not None and not re.fullmatch(runner_pattern, args.runner):
        raise Rejected("--runner: use 1-63 lowercase letters, digits and dashes")
    raw = {"name": args.git_name, "email": args.git_email}
    problems = []
    args.git_identity = identity.validate("", raw, problems)
    if problems:
        problem = problems[0].removesuffix("; ignored")
        raise Rejected(problem.replace("git_identity.", "--git-"))
    names = [repo[0].lower() for repo in [args.control, *args.repo]]
    if len(set(names)) != len(names):
        raise Rejected("--repo: repository names must be distinct")


def _init(svc, args):
    name, slug = args.project
    db = svc.database()
    store = WorkspaceStore(db, bootstrap.WORKSPACE_ID)
    account = bootstrap.LOCAL_ACCOUNT_ID
    with db.transaction_group() as conn:
        coverage.serialize(conn, account)
        project = next((p for p in store.projects_in(conn) if p.slug == slug), None)
        config = _config(args, project.config if project else {})
        bootstrap.ensure(svc)
        control_id = repos.register_control(svc, *args.control)
        if project is None:
            project = store.create_project(
                name=name,
                slug=slug,
                account_id=account,
                board_number=1,
                board_node_id="local-board",
                control_repo_id=control_id,
                repo_ids=[control_id],
                config=config,
            )
        elif (project.account_id, project.control_repo_id) != (account, control_id):
            raise Conflict("--control: project has a different control repository")
        elif config != project.config:
            store.update_project(project.id, config=config)

        workspace = store.workspace()
        for product in args.repo:
            repos.register(svc, workspace, project.id, *product, exist_ok=True)
        if args.runner:
            token = ENROLLMENT_PREFIX + new_token()
            try:
                runners = RunnerStore(db, workspace.id)
                runners.create(
                    args.runner,
                    policy={},
                    max_concurrent_jobs=1,
                    enrollment_hash=token_hash(token),
                )
            except Conflict:
                return None
            return token
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    init = parser.add_subparsers(required=True).add_parser("init", allow_abbrev=False)
    init.add_argument("--project", type=_project, required=True)
    init.add_argument(
        "--control", type=partial(_repository, control=True), required=True
    )
    init.add_argument("--repo", type=_repository, required=True, action="append")
    init.add_argument("--git-name", required=True)
    init.add_argument("--git-email", required=True)
    init.add_argument("--runner")
    for flag in ("--pre-review", "--review"):
        init.add_argument(flag, type=_flow, metavar="RUNTIME[:MODEL]")
    args = parser.parse_args(argv)
    try:
        settings = Settings.from_env()
        if settings.profile != "solo":
            raise Rejected("init requires ATC_PROFILE=solo")
        _validate(args)
        migrate(settings.database_url or "")
        svc = Services.build(settings)
        try:
            token = _init(svc, args)
            if token:
                print(token)
            prepare.plan(svc, bootstrap.WORKSPACE_ID)
        finally:
            svc.close()
    except SettingError as exc:
        init.error(f"invalid settings: {', '.join(exc.names)}")
    except (BoundaryViolation, StateStoreError, bootstrap.SoloDatabaseMismatch) as exc:
        init.error(str(exc))
    except psycopg.Error:
        init.error("PostgreSQL setup could not complete")
    return 0


if __name__ == "__main__":
    sys.exit(main())
