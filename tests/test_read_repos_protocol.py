"""Protocol compatibility for read-repository packets."""

from atc import protocol
from atc.flows import read_repos


def test_protocol_32_cannot_satisfy_a_read_repositories_packet():
    packet: dict[str, object] = {}
    read_repos.apply(
        packet,
        [{"repo": "acme/lib", "id": 8803, "ref": "main"}],
    )

    negotiated = protocol.negotiate(1, protocol.REVIEW_SPEC)

    assert negotiated == protocol.REVIEW_SPEC == 32
    assert packet["min_protocol"] == protocol.READ_REPOS == 33
    assert packet["min_protocol"] > negotiated
