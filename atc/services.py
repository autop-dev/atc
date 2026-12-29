"""The plane's long-lived collaborators, built once per app and shared by routes.

Built from `Settings` in production; tests pass a fake GitHub transport and
in-memory App keys so no test can reach github.com or read a real key file.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping

import httpx

from atc.db import Database, StoreUnavailable
from atc.github.apps import GitHubApps
from atc.github.client import GitHubClient
from atc.runner_releases import RunnerReleases
from atc.settings import AppSettings, Settings
from atc.solo.apps import LocalApps
from atc.solo.client import LocalForge
from atc.store import IdentityStore


@dataclasses.dataclass
class Services:
    settings: Settings
    db: Database | None
    github: GitHubClient | LocalForge
    apps: GitHubApps | LocalApps
    releases: RunnerReleases

    @classmethod
    def build(
        cls,
        settings: Settings,
        *,
        db: Database | None = None,
        github_transport: httpx.BaseTransport | None = None,
        private_keys: Mapping[str, str] | None = None,
    ) -> Services:
        if db is None and settings.database_url:
            db = Database(settings.database_url, max_size=settings.db_pool_size)
        if settings.profile == "solo":
            if github_transport is not None or private_keys is not None:
                raise ValueError("Solo services do not accept GitHub test injections")
            client = LocalForge(db, solo_user=settings.solo_user)
            apps = LocalApps(settings)
            mirrored_apps = {}
            for name in apps.names():
                app = apps[name]
                mirrored_apps[name] = AppSettings(
                    name=app.name,
                    app_id=app.app_id,
                    slug=app.slug,
                    private_key_path="",
                    webhook_secret=app.webhook_secret,
                    bot_user_id=app.bot_user_id,
                )
            settings = dataclasses.replace(
                settings,
                apps=mirrored_apps,
            )
        else:
            client = GitHubClient(
                api_url=settings.github_api_url,
                web_url=settings.github_web_url,
                transport=github_transport,
            )
            apps = GitHubApps.from_settings(
                settings.apps, client, private_keys=private_keys
            )
        releases = RunnerReleases(settings.runner_index_url, transport=github_transport)
        return cls(
            settings=settings, db=db, github=client, apps=apps, releases=releases
        )

    def database(self) -> Database:
        if self.db is None:
            raise StoreUnavailable("ATC_DATABASE_URL is not configured")
        return self.db

    @property
    def identity(self) -> IdentityStore:
        return IdentityStore(self.database())

    def close(self) -> None:
        self.github.close()
        self.releases.close()
        if self.db is not None:
            self.db.close()
