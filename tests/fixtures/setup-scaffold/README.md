`pinned.tar.gz` is `git archive --format=tar.gz
77f8c9655b9bb4f2b07cf63d05b175b8eac18ea3 templates/control-repo LICENSE`
from https://github.com/autop-dev/skills. It includes the upstream Apache-2.0
license and unmodified scaffold manifest, contents and executable modes.

The bootstrap regression serves this fixture through fake GitHub, verifies
the manifest hashes, checks out the published Git tree, and directly executes
the pinned `create-new-feature.sh` without a shell or chmod workaround.
