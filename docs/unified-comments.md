# Unified `@autop` comments

Collaborators with current repository write access can start supported work by
putting a standalone `@autop` at the start of a new issue or pull-request
comment, submitted review body, or inline review comment. Clear requests start
without confirmation and use the existing Coder, Reviewer, and ATC publication
and policy gates.

## Requests

Exact shortcuts are interpreted deterministically:

- `@autop code`
- `@autop review`
- `@autop status`
- `@autop code then review`
- `@autop review then fix`

Other nonempty requests are sent to the isolated runner interpreter, which may
select only one of those bounded templates, ask one focused question, or refuse
the request. A clarification is not a continuing session: reply with a new,
self-contained `@autop` comment. Status replies use allowlisted facts observed
from the current target; unavailable facts are identified rather than guessed.

The handle must be in the first nonblank paragraph, outside quotes and Markdown
code, and followed by whitespace or the end of the line. Bare `@autop`, mixed
role handles, ambiguous review targets, cross-repository targets, unsupported
sequences, stale or edited sources, and requests that fail current access or
policy checks start no role work. At most three logical stages are coordinated,
and existing holds, attempt limits, native links, review readiness, and merge
gates remain authoritative.

Existing `@autop-coder`, `@autop-reviewer`, and leading `/autop` requests retain
their previous behavior. There is no `@autop-atc` compatibility alias and no
new administrative, deployment, merge, retry, cancellation, or priority
command.

## Waiting and rollout

ATC is released before the compatible runner. Deterministic shortcuts continue
to use their established job protocols during that interval. A free-form
request is recorded durably and reports that it is waiting until a runner that
supports the unified-comment interpretation protocol is available; an older
runner cannot claim it. Publishing the new runner protocol requires its parser
and executor together.

Existing main CI performs the approved ATC deployment, followed by the normal
runner patch publication to PyPI/GHCR. Child pull requests do not deploy, and no
manual production or secret step is introduced. If rollback is required, keep
the additive request tables and disable intake through a reviewed code repair.
Do not automatically roll back migrated state or discard/replay pending
requests as new requests.
