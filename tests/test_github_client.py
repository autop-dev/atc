"""`GitHubClient.get_capped`: a bounded read never downloads past its cap."""

from __future__ import annotations

from unittest.mock import Mock

import httpx
import pytest

from atc.github import queries
from atc.github.client import (
    GitHubClient,
    GitHubError,
    GitHubRefused,
    GitHubUnavailable,
)


def _client(handler) -> GitHubClient:
    return GitHubClient(transport=httpx.MockTransport(handler))


def test_a_capped_read_stops_one_byte_past_the_cap():
    pulled = []

    def chunks():
        for _ in range(1000):
            pulled.append(1)
            yield b"x" * 1024

    client = _client(lambda request: httpx.Response(200, content=chunks()))
    body = client.get_capped("/f", what="GET f", bearer="t", cap=4096)
    assert body == b"x" * 4097
    assert len(pulled) < 10  # 1 MB on offer, a handful of KiB read


def test_a_capped_read_returns_a_small_body_whole():
    client = _client(lambda request: httpx.Response(200, content=b"<svg/>"))
    assert client.get_capped("/f", what="GET f", bearer="t", cap=4096) == b"<svg/>"


@pytest.mark.parametrize("status,error", [(404, GitHubError), (502, GitHubUnavailable)])
def test_a_capped_read_maps_refusals_like_request(status, error):
    client = _client(lambda request: httpx.Response(status, content=b"secret-body"))
    with pytest.raises(error) as caught:
        client.get_capped("/f", what="GET f", bearer="t", cap=10)
    assert caught.value.status == status and "secret" not in str(caught.value)
    assert type(caught.value) is error


def test_a_capped_read_sends_the_token_and_accept_header():
    seen = {}

    def handler(request):
        seen.update(request.headers)
        return httpx.Response(200, content=b"ok")

    client = _client(handler)
    client.get_capped("/f", what="GET f", bearer="tok", cap=10, accept="raw")
    assert seen["authorization"] == "Bearer tok" and seen["accept"] == "raw"
    # Never compressed: a gzip chunk could inflate far past the cap.
    assert seen["accept-encoding"] == "identity"


def test_public_bytes_is_anonymous_and_capped():
    client = Mock()
    client.get_capped.return_value = b"manifest"

    assert (
        queries.public_bytes(
            client,
            "autop-dev/skills",
            "templates/control-repo/manifest.json",
            "v1.2.3",
            262_144,
            what="GET public scaffold manifest",
        )
        == b"manifest"
    )
    client.get_capped.assert_called_once_with(
        "/repos/autop-dev/skills/contents/templates/control-repo/manifest.json",
        what="GET public scaffold manifest",
        bearer=None,
        cap=262_144,
        params={"ref": "v1.2.3"},
        accept="application/vnd.github.raw+json",
    )


def test_an_identity_label_in_any_case_is_read():
    client = _client(
        lambda request: httpx.Response(
            200, headers={"Content-Encoding": " Identity "}, content=iter([b"ok"])
        )
    )
    assert client.get_capped("/f", what="GET f", bearer="t", cap=10) == b"ok"


def test_a_compressed_body_is_refused_unread():
    """Identity was asked for; a server that compresses anyway could inflate
    past the cap inside one chunk, so its body is never decoded."""
    import gzip

    bomb = gzip.compress(b"x" * 1_000_000)  # streamed, as from the network
    client = _client(
        lambda request: httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, content=iter([bomb])
        )
    )
    with pytest.raises(GitHubError) as caught:
        client.get_capped("/f", what="GET f", bearer="t", cap=10)
    # A refusal of this body, not an outage to retry forever.
    assert type(caught.value) is GitHubError


@pytest.mark.parametrize("path", ["a/../b", "../x", "a//b", "/a", "a/./b", ""])
def test_a_contents_url_never_carries_a_dot_segment(path):
    """httpx would resolve `..` past `contents/` into another repository."""
    with pytest.raises(GitHubError):
        queries._contents_url("acme/control", path)
    assert queries._contents_url("acme/control", "a b/c%.md").endswith(
        "/contents/a%20b/c%25.md"
    )


def test_a_capped_read_transport_failure_is_unavailable():
    def handler(request):
        raise httpx.ConnectError("down")

    with pytest.raises(GitHubUnavailable):
        _client(handler).get_capped("/f", what="GET f", bearer="t", cap=10)


# ── Query strings written into the path survive the page parameters ─────────
#
# httpx replaces a URL's query when `params` is passed, so until the client
# merged them the five listings that wrote `?state=open&labels=…` into the
# path downloaded every open issue and pull request of the repository on
# every plane action, and looked for one marker among them.


def _record(seen: list[httpx.URL]):
    def handler(request):
        seen.append(request.url)
        return httpx.Response(200, json=[])

    return handler


def test_a_filter_in_the_path_reaches_github_with_the_page_parameters():
    seen: list[httpx.URL] = []
    client = _client(_record(seen))
    client.paginate_list(
        "/repos/o/r/issues?state=open&labels=human-task", bearer="t", what="GET issues"
    )
    (url,) = seen
    assert url.path == "/repos/o/r/issues"
    assert dict(url.params) == {
        "state": "open",
        "labels": "human-task",
        "per_page": "100",
        "page": "1",
    }


def test_a_filter_in_params_and_a_keyed_listing_keep_the_path_query():
    seen: list[httpx.URL] = []

    def handler(request):
        seen.append(request.url)
        return httpx.Response(200, json={"total_count": 0, "items": []})

    client = _client(handler)
    list(
        client.paginate(
            "/search/issues?q=is:open",
            key="items",
            bearer="t",
            what="GET search",
            params={"sort": "updated"},
        )
    )
    (url,) = seen
    assert dict(url.params) == {
        "q": "is:open",
        "sort": "updated",
        "per_page": "100",
        "page": "1",
    }


def test_explicit_params_win_over_the_path_query():
    seen: list[httpx.URL] = []
    client = _client(_record(seen))
    client.request(
        "GET",
        "/repos/o/r/issues?state=open",
        what="GET issues",
        params={"state": "all"},
    )
    (url,) = seen
    assert dict(url.params) == {"state": "all"}


def test_a_request_without_params_leaves_the_url_alone():
    seen: list[httpx.URL] = []
    client = _client(_record(seen))
    client.request(
        "GET", "/repos/o/r/issues?state=open&labels=a%2Cb", what="GET issues"
    )
    (url,) = seen
    assert str(url).endswith("/repos/o/r/issues?state=open&labels=a%2Cb")


@pytest.mark.parametrize(
    "url",
    [
        "/repos/acme/./issues",
        "/repos/acme/../issues",
        "/repos/acme/%2e/issues",
        "/repos/acme/%2E%2e/issues",
        "https://api.github.test/repos/acme/%2e%2E/issues?page=2",
    ],
)
def test_dot_segments_are_refused_before_io(url):
    seen = []
    client = _client(lambda request: seen.append(request) or httpx.Response(200))
    with pytest.raises(GitHubRefused) as caught:
        client.request("GET", url, what="GET intended endpoint")
    assert seen == []
    assert str(caught.value) == "GitHub request refused for GET intended endpoint"
    assert url not in str(caught.value)
