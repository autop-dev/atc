"""Thin GitHub HTTP client: REST, GraphQL, and the OAuth web endpoints.

One `httpx.Client` per plane process. Tests (and a local plane) inject a
transport, so no code path here can reach the real GitHub unless production
configuration asks it to.

Error discipline: a `GitHubError` carries the HTTP status, the method, and the
path template the *caller* named — never a token, a query string, or a
response body, any of which can echo a credential back.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any, NoReturn
from urllib.parse import parse_qsl, unquote, urlsplit

import httpx

_API_VERSION = "2022-11-28"
_USER_AGENT = "autop-atc"


class GitHubError(RuntimeError):
    """GitHub answered, but not with success."""

    def __init__(self, status: int, what: str):
        super().__init__(f"GitHub returned {status} for {what}")
        self.status = status


class GitHubUnavailable(GitHubError):
    """GitHub could not be reached or answered 5xx; callers fail closed."""


class GitHubRefused(GitHubError):
    """The client refused an unsafe request before contacting GitHub."""

    def __init__(self, what: str):
        RuntimeError.__init__(self, f"GitHub request refused for {what}")
        self.status = 0


def _refuse_dot_segments(url: str, what: str) -> None:
    path = urlsplit(url).path
    if any(unquote(segment) in {".", ".."} for segment in path.split("/")):
        raise GitHubRefused(what)


def _throttled(response: httpx.Response) -> bool:
    """A 429, or a 403 that is GitHub's primary or secondary rate limit:
    `x-ratelimit-remaining: 0`, a `retry-after`, or a body naming the limit
    (a secondary limit may carry neither header). Only the first KiB of the
    body is read; it is inspected, never echoed."""
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    headers = response.headers
    if headers.get("x-ratelimit-remaining") == "0" or "retry-after" in headers:
        return True
    head = bytearray()
    for chunk in response.iter_bytes():
        head += chunk
        if len(head) >= 1024:
            break
    return b"rate limit" in bytes(head[:1024]).lower()


def _refuse(status: int, what: str) -> NoReturn:
    if status >= 500:
        raise GitHubUnavailable(status, what)
    raise GitHubError(status, what)


def _merge_query(url: str, params: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Move `url`'s query string under `params` (explicit `params` win). httpx
    replaces a URL's query wholesale when `params` is given, so the page
    parameters that `paginate` and `paginate_list` add used to drop every
    filter a caller wrote into the path: `/issues?state=open&labels=autop`
    listed every open issue and pull request of the repository, in full, on
    every plane action that looked for one labelled issue."""
    base, sep, query = url.partition("?")
    if not sep:
        return url, dict(params)
    merged: dict[str, Any] = dict(parse_qsl(query, keep_blank_values=True))
    merged.update(params)
    return base, merged


class GitHubClient:
    def __init__(
        self,
        *,
        api_url: str = "https://api.github.com",
        web_url: str = "https://github.com",
        transport: httpx.BaseTransport | None = None,
        timeout: float = 20,
    ):
        self.api_url = api_url.rstrip("/")
        self.web_url = web_url.rstrip("/")
        self._http = httpx.Client(
            transport=transport,
            timeout=timeout,
            headers={"User-Agent": _USER_AGENT, "X-GitHub-Api-Version": _API_VERSION},
            follow_redirects=False,
        )

    def close(self) -> None:
        self._http.close()

    def request(
        self,
        method: str,
        url: str,
        *,
        what: str,
        bearer: str | None = None,
        json: Any = None,
        params: Mapping[str, Any] | None = None,
        data: Mapping[str, Any] | None = None,
        auth: tuple[str, str] | None = None,
        ok: tuple[int, ...] = (200, 201, 204),
        accept: str = "application/vnd.github+json",
    ) -> httpx.Response:
        """One request. `what` is the non-secret label used in errors and logs."""
        headers = {"Accept": accept}
        if bearer is not None:
            headers["Authorization"] = f"Bearer {bearer}"
        full = url if url.startswith("http") else f"{self.api_url}{url}"
        _refuse_dot_segments(full, what)
        if params is not None:
            full, params = _merge_query(full, params)
        try:
            response = self._http.request(
                method,
                full,
                headers=headers,
                json=json,
                params=params,
                data=data,
                auth=auth,
            )
        except httpx.HTTPError as exc:
            raise GitHubUnavailable(0, what) from exc
        if response.status_code in ok:
            return response
        _refuse(response.status_code, what)

    def get_capped(
        self,
        url: str,
        *,
        what: str,
        bearer: str | None,
        cap: int,
        params: Mapping[str, Any] | None = None,
        accept: str = "application/vnd.github+json",
    ) -> bytes:
        """A 200 GET's body, cut at `cap` + 1 bytes: a longer body is never
        read past that, so the caller sees it is over `cap` without holding it."""
        # Identity: a compressed chunk could inflate far past the cap before
        # the length check sees it.
        headers = {
            "Accept": accept,
            "Accept-Encoding": "identity",
        }
        if bearer is not None:
            headers["Authorization"] = f"Bearer {bearer}"
        body = bytearray()
        full = f"{self.api_url}{url}"
        _refuse_dot_segments(full, what)
        try:
            with self._http.stream(
                "GET", full, headers=headers, params=params
            ) as response:
                if response.status_code == 200:
                    # Identity was asked for; a compressed body is refused
                    # unread rather than inflated past the cap.
                    coding = response.headers.get("content-encoding", "identity")
                    if coding.strip().lower() != "identity":
                        raise GitHubError(200, f"{what} (encoded body)")
                    for chunk in response.iter_bytes():
                        body += chunk
                        if len(body) > cap:
                            break
                    return bytes(body[: cap + 1])
                if _throttled(response):
                    raise GitHubUnavailable(response.status_code, what)
        except httpx.HTTPError as exc:
            raise GitHubUnavailable(0, what) from exc
        _refuse(response.status_code, what)

    def paginate(
        self,
        path: str,
        *,
        key: str,
        bearer: str,
        what: str,
        params: Mapping[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield items across `per_page=100` pages of a `{total_count, key: [...]}`
        listing until GitHub returns a short page."""
        page = 1
        while True:
            body = self.request(
                "GET",
                path,
                what=what,
                bearer=bearer,
                params={**(params or {}), "per_page": 100, "page": page},
            ).json()
            items = body.get(key) or []
            yield from items
            if len(items) < 100:
                return
            page += 1

    def paginate_list(
        self,
        path: str,
        *,
        bearer: str,
        what: str,
        limit: int | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> list[Any]:
        """Collect a bare-array listing (`/pulls/{n}/files`, `/reviews`,
        `/issues/{n}/comments`) across `per_page=100` pages. With `limit`, stop
        once more than `limit` items were seen: callers treat that as
        "possibly truncated", exactly like the core's 3,000-file ceiling.
        Filters may go in `params` or in `path`'s query string; both reach
        GitHub (`_merge_query`)."""
        items: list[Any] = []
        page = 1
        while True:
            body = self.request(
                "GET",
                path,
                what=what,
                bearer=bearer,
                params={**(params or {}), "per_page": 100, "page": page},
            ).json()
            if not isinstance(body, list):
                raise GitHubError(200, f"{what} (not a list)")
            items.extend(body)
            if len(body) < 100 or (limit is not None and len(items) > limit):
                return items
            page += 1

    def graphql(
        self,
        query: str,
        variables: Mapping[str, Any],
        *,
        bearer: str,
        what: str,
        accept: str = "application/vnd.github+json",
    ) -> dict[str, Any]:
        response = self.request(
            "POST",
            "/graphql",
            what=what,
            bearer=bearer,
            json={"query": query, "variables": dict(variables)},
            accept=accept,
        )
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            # A proxy's page, a cut body: GitHub's failure (retried), never a
            # decoding error that skips the caller's error handling.
            raise GitHubUnavailable(response.status_code, f"{what} (unreadable body)")
        if body.get("errors"):
            # GraphQL reports "not found / not permitted" as a 200 with errors.
            types = sorted({str(e.get("type") or "ERROR") for e in body["errors"]})
            raise GitHubError(200, f"{what} ({', '.join(types)})")
        return body.get("data") or {}

    def graphql_aliases(
        self, query: str, *, bearer: str, what: str
    ) -> tuple[dict[str, Any], set[str]]:
        """A query of independent top-level aliases whose errors are per alias:
        returns (data, failed aliases). One alias GitHub cannot resolve — a
        deleted issue, a repository the installation cannot see — answers
        NOT_FOUND for that alias alone and must not hide the others' data.
        An error without an alias path, or no data at all, fails the whole
        query as `graphql` does."""
        response = self.request(
            "POST",
            "/graphql",
            what=what,
            bearer=bearer,
            json={"query": query, "variables": {}},
        )
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise GitHubUnavailable(response.status_code, f"{what} (unreadable body)")
        errors = [e for e in body.get("errors") or [] if isinstance(e, dict)]
        data = body.get("data")
        failed: set[str] = set()
        for error in errors:
            path = error.get("path")
            if not isinstance(data, dict) or not path or not isinstance(path[0], str):
                types = sorted({str(e.get("type") or "ERROR") for e in errors})
                raise GitHubError(200, f"{what} ({', '.join(types)})")
            failed.add(path[0])
        return (data if isinstance(data, dict) else {}), failed
