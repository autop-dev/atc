"""Local stand-ins for the plane's three GitHub App identities."""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Iterable, Mapping

from atc.github.apps import TOKEN_TTL, AppNotConfigured, InstallationToken
from atc.settings import Settings

_SLUGS = {
    "atc": "autop-atc",
    "coder": "autop-coder",
    "reviewer": "autop-reviewer",
}
LOCAL_CODER_BOT_USER_ID = 105


@dataclasses.dataclass(frozen=True)
class LocalApp:
    name: str
    slug: str
    app_id: str
    token: str
    bot_user_id: int | None = None
    webhook_secret: str = ""

    def jwt(self) -> str:
        return self.token

    def installation_token(
        self,
        installation_id: int,
        *,
        repository_ids: Iterable[int] | None = None,
        permissions: Mapping[str, str] | None = None,
        **_: object,
    ) -> InstallationToken:
        repos = (
            tuple(sorted({int(repo) for repo in repository_ids}))
            if repository_ids
            else None
        )
        return InstallationToken(
            token=self.token,
            expires_at=time.time() + TOKEN_TTL,
            installation_id=int(installation_id),
            permissions=dict(permissions or {}),
            repository_ids=repos,
        )

    def forget(self, installation_id: int) -> None:
        pass


class LocalApps:
    """The configured local identities by the same names cloud callers use."""

    def __init__(self, settings: Settings):
        self._apps = {
            name: LocalApp(
                name,
                slug,
                f"solo-{name}",
                f"solo-local-{name}",
                LOCAL_CODER_BOT_USER_ID if name == "coder" else None,
            )
            for name, slug in _SLUGS.items()
        }

    def __contains__(self, name: str) -> bool:
        return name in self._apps

    def __getitem__(self, name: str) -> LocalApp:
        try:
            return self._apps[name]
        except KeyError:
            raise AppNotConfigured(f"GitHub App {name!r} is not configured") from None

    def names(self) -> list[str]:
        return sorted(self._apps)
