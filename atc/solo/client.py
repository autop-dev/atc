"""The Solo forge boundary: local operations only, never raw HTTP."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NoReturn

from atc.db import Database
from atc.github.client import GitHubError
from atc.solo import ops

if TYPE_CHECKING:
    from atc.services import Services
    from atc.store.records import JobRecord


class ForgeUnsupported(GitHubError):
    """A raw forge operation that has no local counterpart."""

    def __init__(self, what: str):
        RuntimeError.__init__(self, f"{what} is not available in Solo")
        self.status = 0


class LocalForge:
    """The local counterpart selected by the Solo profile."""

    api_url = ""
    web_url = ""

    def __init__(self, db: Database | None, *, solo_user: str = "local"):
        self.db = db
        self.solo_user = solo_user
        self.local_forge = self
        self.refused: list[str] = []

    def close(self) -> None:
        pass

    def after_settle(self, svc: Services, job: JobRecord) -> None:
        if job.mutating and job.repo_id is not None:
            from atc.solo import heads

            heads.observe(svc, job.repo_id)

    def call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        """Call the registered local counterpart with this forge first."""
        operation = ops.OPS.get(name)
        if operation is None:
            self._unsupported(name)
        return operation(self, *args, **kwargs)

    def _unsupported(self, what: str) -> NoReturn:
        self.refused.append(what)
        raise ForgeUnsupported(what)

    def request(self, *args: Any, what: str, **kwargs: Any) -> NoReturn:
        self._unsupported(what)

    def graphql(self, *args: Any, what: str, **kwargs: Any) -> NoReturn:
        self._unsupported(what)

    def graphql_aliases(self, *args: Any, what: str, **kwargs: Any) -> NoReturn:
        self._unsupported(what)

    def paginate(self, *args: Any, what: str, **kwargs: Any) -> NoReturn:
        self._unsupported(what)

    def paginate_list(self, *args: Any, what: str, **kwargs: Any) -> NoReturn:
        self._unsupported(what)

    def get_capped(self, *args: Any, what: str, **kwargs: Any) -> NoReturn:
        self._unsupported(what)
