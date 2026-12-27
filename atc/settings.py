"""Environment-driven settings and the credential boundary check.

Every knob is an `ATC_*` variable so that nothing the Autopilot receiver reads
(`AUTOPILOT_*`, `GH_TOKEN`, provider keys) can leak in by inheritance when a
developer runs both on one machine.

The boundary check is the load-bearing part of this module. The plane must be
able to run *without* any provider credential or personal access token: every
model call happens on a runner, and every GitHub write uses an App installation
token minted from a key the plane owns. If one of the forbidden variables is
present at startup we refuse to start rather than silently carry a secret the
architecture says we do not hold — a passing test suite cannot prove absence
of a credential, but a startup check can enforce it in production.

Settings are read once per `Settings.from_env()` call rather than at import
time so tests can build several configurations in one process.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

# Variables the plane must never see. Provider credentials belong to the
# customer's runner; PATs are replaced by App installation tokens; the receiver's
# own namespace is excluded so an inherited `.env` cannot reconfigure ATC.
FORBIDDEN_ENV_KEYS: frozenset[str] = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "MOONSHOT_API_KEY",
        "GH_PAT",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "PROJECT_TOKEN",
    }
)
FORBIDDEN_ENV_PREFIXES: tuple[str, ...] = ("AUTOPILOT_", "AUTOPILOT_TOKEN_")


# The three vendor Apps (D18) and the env prefix each one's variables use.
APP_ENV_PREFIXES: dict[str, str] = {
    "atc": "ATC_",
    "coder": "ATC_CODER_",
    "reviewer": "ATC_REVIEWER_",
}
_DEFAULT_SLUGS = {
    "atc": "autop-atc",
    "coder": "autop-coder",
    "reviewer": "autop-reviewer",
}

_APP_SETTING_SUFFIXES = (
    "APP_ID",
    "APP_SLUG",
    "PRIVATE_KEY_PATH",
    "WEBHOOK_SECRET",
)


# GitHub's login rule: 1-39 alphanumerics or single inner hyphens.
_GITHUB_LOGIN = re.compile(r"^[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,38}$")


class SettingError(ValueError):
    """A refused setting. `names` are the variables at fault, never a value:
    the message may quote one (an allowlist entry is a login), so a caller
    that must stay value-free reports `names` only (FR-012)."""

    def __init__(self, message: str, *names: str) -> None:
        super().__init__(message)
        self.names = names


def _signup_allowlist(env: Mapping[str, str]) -> frozenset[str] | None:
    """`ATC_SIGNUP_ALLOWLIST` (D99): unset means open signup; *present*, even
    empty, means only these logins may create a tenant. Entries are GitHub
    logins, case-insensitive, separated by commas or whitespace, with an
    optional leading `@`. A malformed entry fails startup rather than silently
    locking a person out (or in) through a typo."""
    raw = env.get("ATC_SIGNUP_ALLOWLIST")
    if raw is None:
        return None
    logins = set()
    for entry in re.split(r"[\s,]+", raw):
        login = entry.strip().removeprefix("@").lower()
        if not login:
            continue
        if not _GITHUB_LOGIN.match(login):
            raise SettingError(
                f"ATC_SIGNUP_ALLOWLIST: {entry!r} is not a GitHub login",
                "ATC_SIGNUP_ALLOWLIST",
            )
        logins.add(login)
    return frozenset(logins)


class BoundaryViolation(RuntimeError):
    """A forbidden credential-shaped variable is present in the environment."""


def boundary_violations(env: Mapping[str, str]) -> list[str]:
    """Return the names (never the values) of forbidden variables in `env`."""
    names = {k for k in env if k in FORBIDDEN_ENV_KEYS}
    names |= {k for k in env if k.startswith(FORBIDDEN_ENV_PREFIXES)}
    return sorted(names)


def _profile(env: Mapping[str, str]) -> str:
    profile = env.get("ATC_PROFILE", "cloud")
    if profile not in {"cloud", "solo"}:
        raise SettingError(
            "ATC_PROFILE must be one of: cloud, solo",
            "ATC_PROFILE",
        )
    return profile


def _solo_github_settings(env: Mapping[str, str]) -> list[str]:
    names = {
        f"{prefix}{suffix}"
        for prefix in APP_ENV_PREFIXES.values()
        for suffix in _APP_SETTING_SUFFIXES
        if f"{prefix}{suffix}" in env
    }
    names |= {
        name
        for name in ("ATC_CODER_BOT_USER_ID", "ATC_CLIENT_ID", "ATC_CLIENT_SECRET")
        if name in env
    }
    return sorted(names)


def _int(env: Mapping[str, str], name: str, default: int, *, minimum: int) -> int:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise SettingError(f"{name} must be an integer, got {raw!r}", name) from exc
    if value < minimum:
        raise SettingError(f"{name} must be >= {minimum}, got {value}", name)
    return value


@dataclass(frozen=True)
class AppSettings:
    """One GitHub App's identity. The key stays on disk until first use."""

    name: str
    app_id: str
    slug: str
    private_key_path: str
    webhook_secret: str
    # The Coder App's bot account user id: the default commit author's noreply
    # address (spec 027). Public; required for `coder`, None for the others.
    bot_user_id: int | None = None

    def __repr__(self) -> str:
        return f"AppSettings(name={self.name!r}, app_id={self.app_id!r}, slug={self.slug!r})"


def _apps(env: Mapping[str, str]) -> dict[str, AppSettings]:
    """Configured Apps. All-or-nothing per App: a half-configured App is an
    operator error that must fail at startup, not at the first webhook."""
    apps: dict[str, AppSettings] = {}
    for name, prefix in APP_ENV_PREFIXES.items():
        values = {
            key: env.get(f"{prefix}{key}", "").strip()
            for key in ("APP_ID", "PRIVATE_KEY_PATH", "WEBHOOK_SECRET")
        }
        if not any(values.values()):
            continue
        missing = [f"{prefix}{k}" for k, v in values.items() if not v]
        if missing:
            raise SettingError(
                f"GitHub App {name!r} is half-configured; set {missing}", *missing
            )
        apps[name] = AppSettings(
            name=name,
            app_id=values["APP_ID"],
            slug=env.get(f"{prefix}APP_SLUG", "") or _DEFAULT_SLUGS[name],
            private_key_path=values["PRIVATE_KEY_PATH"],
            webhook_secret=values["WEBHOOK_SECRET"],
            bot_user_id=_bot_user_id(env, prefix) if name == "coder" else None,
        )
    return apps


def _bot_user_id(env: Mapping[str, str], prefix: str) -> int:
    variable = f"{prefix}BOT_USER_ID"
    raw = env.get(variable, "").strip()
    if not (raw.isascii() and raw.isdigit() and int(raw) > 0):
        raise SettingError(
            f"GitHub App 'coder' needs {variable} (the bot account's numeric user"
            " id: gh api /users/<slug>[bot] --jq .id)",
            variable,
        )
    return int(raw)


@dataclass(frozen=True)
class Settings:
    """Immutable snapshot of the plane's configuration.

    Secrets are held here in memory only; `__repr__` is overridden so a settings
    object can never print them into a log or a traceback.
    """

    database_url: str | None
    public_url: str
    web_origin: str
    session_secret: str | None
    profile: str = "cloud"
    solo_user: str = "local"
    event_retention_days: int = 90
    runner_claim_wait_seconds: int = 30
    runner_lease_seconds: int = 60
    runner_heartbeat_seconds: int = 15
    trusted_origins: tuple[str, ...] = field(default_factory=tuple)
    apps: Mapping[str, AppSettings] = field(default_factory=dict)
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = None
    # Overridable only so a local plane can point at a fake; production uses
    # the defaults.
    github_api_url: str = "https://api.github.com"
    github_web_url: str = "https://github.com"
    # The package index the scheduler polls for the latest runner (spec 028).
    runner_index_url: str = "https://pypi.org/pypi/autop-runner/json"
    session_ttl_seconds: int = 14 * 24 * 3600
    db_pool_size: int = 10
    # The core's AUTOPILOT_PROVIDER_FALLBACK_COOLDOWN_SECONDS: how long an
    # exhausted provider route is skipped when the runtime gave no reset time.
    provider_cooldown_seconds: int = 900
    # None: anyone may register. A set: only these lowercased logins may create
    # an approved tenant; everyone else is waitlisted (D99). Pending tenants stay
    # waitlisted even when their login is listed.
    signup_allowlist: frozenset[str] | None = None
    # The deployed commit (compose passes ATC_TAG as ATC_BUILD); empty locally.
    build: str = ""

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        violations = boundary_violations(env)
        if violations:
            raise BoundaryViolation(
                "refusing to start: forbidden credential variables present: "
                + ", ".join(violations)
            )
        profile = _profile(env)
        if profile == "solo" and (mixed := _solo_github_settings(env)):
            raise BoundaryViolation(
                "refusing to start Solo with GitHub settings present: "
                + ", ".join(mixed)
            )
        public_url = env.get("ATC_PUBLIC_URL", "http://127.0.0.1:8000").rstrip("/")
        web_origin = env.get("ATC_WEB_ORIGIN", "http://127.0.0.1:5173").rstrip("/")
        return cls(
            database_url=env.get("ATC_DATABASE_URL") or None,
            public_url=public_url,
            web_origin=web_origin,
            session_secret=env.get("ATC_SESSION_SECRET") or None,
            profile=profile,
            solo_user=env.get("ATC_SOLO_USER") or "local",
            event_retention_days=_int(env, "ATC_EVENT_RETENTION_DAYS", 90, minimum=1),
            runner_claim_wait_seconds=_int(
                env, "ATC_RUNNER_CLAIM_WAIT_SECONDS", 30, minimum=1
            ),
            runner_lease_seconds=_int(env, "ATC_RUNNER_LEASE_SECONDS", 60, minimum=5),
            runner_heartbeat_seconds=_int(
                env, "ATC_RUNNER_HEARTBEAT_SECONDS", 15, minimum=1
            ),
            trusted_origins=(web_origin, public_url),
            apps=_apps(env),
            build=(env.get("ATC_BUILD") or "")[:64],
            signup_allowlist=_signup_allowlist(env),
            oauth_client_id=env.get("ATC_CLIENT_ID") or None,
            oauth_client_secret=env.get("ATC_CLIENT_SECRET") or None,
            github_api_url=env.get(
                "ATC_GITHUB_API_URL", "https://api.github.com"
            ).rstrip("/"),
            github_web_url=env.get("ATC_GITHUB_WEB_URL", "https://github.com").rstrip(
                "/"
            ),
            # Kept as given: a trailing slash is part of the index's path.
            runner_index_url=(
                env.get("ATC_RUNNER_INDEX_URL", "").strip()
                or "https://pypi.org/pypi/autop-runner/json"
            ),
            session_ttl_seconds=_int(
                env, "ATC_SESSION_TTL_SECONDS", 14 * 24 * 3600, minimum=300
            ),
            db_pool_size=_int(env, "ATC_DB_POOL_SIZE", 10, minimum=2),
            provider_cooldown_seconds=_int(
                env, "ATC_PROVIDER_FALLBACK_COOLDOWN_SECONDS", 900, minimum=0
            ),
        )

    def __repr__(self) -> str:  # never leak secrets through repr/logging
        return (
            f"Settings(public_url={self.public_url!r}, web_origin={self.web_origin!r}, "
            f"database={'set' if self.database_url else 'unset'}, "
            f"session_secret={'set' if self.session_secret else 'unset'}, "
            f"profile={self.profile!r}, "
            f"apps={sorted(self.apps)}, "
            f"signup={'open' if self.signup_allowlist is None else 'allowlist'}, "
            f"oauth={'set' if self.oauth_client_secret else 'unset'})"
        )
