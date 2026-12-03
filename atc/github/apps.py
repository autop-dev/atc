"""GitHub App identities: JWTs and installation tokens for the three Apps.

Ported from the core's `github_app.py`, keeping its minting and caching rules
(60-minute tokens, re-mint when less than 5 minutes remain, a lock per App so
concurrent callers mint once) and dropping what multi-tenancy makes wrong:

* No installation discovery by "first installation" or by org login. Every
  caller names the installation id it got from `app_installations`, which was
  written only from a verified webhook — so the plane can never mint a token
  for an installation it was not told about, and never one for a
  personal-account (rejected) installation.
* No PAT fallback: an unconfigured App is an error, not an empty string.
* Tokens can be narrowed to repository ids and a permission subset. That is
  how per-job Coder tokens (D-A) are scoped to exactly the job's repository.

`InstallationToken.__repr__` hides the token, so logging one is harmless.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import pathlib
import threading
import time
from collections.abc import Callable, Iterable, Mapping

import jwt

from atc.github.client import GitHubClient
from atc.settings import AppSettings

TOKEN_TTL = 3600
REFRESH_MARGIN = 300


@dataclasses.dataclass(frozen=True)
class InstallationToken:
    token: str
    expires_at: float
    installation_id: int
    permissions: Mapping[str, str]
    repository_ids: tuple[int, ...] | None

    def __repr__(self) -> str:
        return (
            f"InstallationToken(installation_id={self.installation_id}, "
            f"expires_at={self.expires_at}, repository_ids={self.repository_ids})"
        )


class AppNotConfigured(RuntimeError):
    pass


class GitHubApp:
    """One App: signs JWTs with its key and mints/caches installation tokens."""

    def __init__(
        self,
        settings: AppSettings,
        client: GitHubClient,
        *,
        private_key: str | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.name = settings.name
        self.app_id = settings.app_id
        self.slug = settings.slug
        self.webhook_secret = settings.webhook_secret
        self._key_path = settings.private_key_path
        self._key = private_key
        self._client = client
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: dict[tuple, InstallationToken] = {}

    def __repr__(self) -> str:
        return f"GitHubApp(name={self.name!r}, app_id={self.app_id!r})"

    def _private_key(self) -> str:
        if self._key is None:
            self._key = pathlib.Path(self._key_path).expanduser().read_text()
        return self._key

    def jwt(self) -> str:
        now = int(self._clock())
        # iat backdated 60 s for clock drift; GitHub caps exp at 10 minutes.
        payload = {"iat": now - 60, "exp": now + 540, "iss": self.app_id}
        return jwt.encode(payload, self._private_key(), algorithm="RS256")

    def installation_token(
        self,
        installation_id: int,
        *,
        repository_ids: Iterable[int] | None = None,
        permissions: Mapping[str, str] | None = None,
        min_remaining: int = REFRESH_MARGIN,
        fresh: bool = False,
    ) -> InstallationToken:
        """`fresh=True` mints a token that is neither taken from nor put into the
        cache — per-job Coder tokens (D-A) are never shared between jobs."""
        repos = (
            tuple(sorted({int(r) for r in repository_ids})) if repository_ids else None
        )
        perms = tuple(sorted((permissions or {}).items())) or None
        key = (int(installation_id), repos, perms)
        margin = min(min_remaining, TOKEN_TTL - 600)
        with self._lock:
            cached = None if fresh else self._cache.get(key)
            if cached is not None and cached.expires_at - self._clock() > margin:
                return cached
            body: dict[str, object] = {}
            if repos:
                body["repository_ids"] = list(repos)
            if perms:
                body["permissions"] = dict(perms)
            data = self._client.request(
                "POST",
                f"/app/installations/{int(installation_id)}/access_tokens",
                what=f"{self.name} installation token",
                bearer=self.jwt(),
                json=body or None,
                ok=(201,),
            ).json()
            expires = data.get("expires_at")
            token = InstallationToken(
                token=data["token"],
                expires_at=(
                    dt.datetime.fromisoformat(expires).timestamp()
                    if expires
                    else self._clock() + TOKEN_TTL
                ),
                installation_id=int(installation_id),
                permissions=dict(data.get("permissions") or {}),
                repository_ids=repos,
            )
            if not fresh:
                self._cache[key] = token
            return token

    def forget(self, installation_id: int) -> None:
        """Drop cached tokens after an uninstall/suspend so none is reused."""
        with self._lock:
            for key in [k for k in self._cache if k[0] == int(installation_id)]:
                del self._cache[key]


class GitHubApps:
    """The configured Apps by name ('atc', 'coder', 'reviewer')."""

    def __init__(self, apps: Mapping[str, GitHubApp]):
        self._apps = dict(apps)

    @classmethod
    def from_settings(
        cls,
        settings: Mapping[str, AppSettings],
        client: GitHubClient,
        *,
        private_keys: Mapping[str, str] | None = None,
    ) -> GitHubApps:
        keys = private_keys or {}
        return cls(
            {
                n: GitHubApp(s, client, private_key=keys.get(n))
                for n, s in settings.items()
            }
        )

    def __contains__(self, name: str) -> bool:
        return name in self._apps

    def __getitem__(self, name: str) -> GitHubApp:
        try:
            return self._apps[name]
        except KeyError:
            raise AppNotConfigured(f"GitHub App {name!r} is not configured") from None

    def names(self) -> list[str]:
        return sorted(self._apps)
