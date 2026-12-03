"""Split the collected suite across CI shard jobs.

The unit is the test, not the test module: per-test cost varies from about
0.25 s to 1.5 s between files on CI's two-core runners (database-heavy flow
modules against pure ones), so a split by whole files with equal item counts
left one shard twice as long as another (S043-5). Spreading every file across
all shards costs nothing extra: each shard collects, and so imports, the whole
tree anyway, and the suite has no module-scoped fixtures. The assignment is a
pure function of the collected node ids and the shard count, because
pytest-xdist requires every worker of a shard to collect the same items and
aborts on a mismatch. CI's three `tests` shards are the only caller
(`tests/conftest.py`'s `pytest_collection_modifyitems`); a local run never
shards.
"""

from __future__ import annotations

from collections.abc import Iterable


def assign(nodeids: Iterable[str], shards: int) -> dict[str, int]:
    """Round-robin over the sorted node ids: the k-th goes to shard k mod
    `shards`, so shard sizes differ by at most one and each file's tests are
    dealt across every shard."""
    if shards < 1:
        raise ValueError(f"shard count must be at least 1, got {shards}")
    return {nodeid: k % shards for k, nodeid in enumerate(sorted(set(nodeids)))}
